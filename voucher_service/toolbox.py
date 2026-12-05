"""Toolbox fleet scheduling for one business day (Python stdlib only).

The domain rules implemented here are deliberately strict and exact:

* every business day has its own inventory of interchangeable same-type
  toolboxes, each with a home store and an earliest departure time;
* directed travel minutes between stores may form multi-hop routes; a missing
  reachable route means the box cannot cross between those stores;
* one voucher benefit unit booked into a slot that declares a
  ``toolbox_type`` consumes **one** toolbox of that type for the whole slot
  interval (the box must be at the store by slot start and may only leave
  after the slot end);
* independent borrows and confirmed services pin a concrete box id (fixed
  segments); held reservations only carry flexible, interchangeable demand and
  may be re-assigned by every re-plan.

The solver is a complete backtracking search (MRV + deterministic box order)
over chain insertion.  Times are minutes since midnight of the business day;
all arithmetic is integer.
"""
from __future__ import annotations

from bisect import bisect_left
from typing import Any

INF = 10 ** 9


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

def parse_clock(value: Any, field: str = "time") -> int:
    """Parse ``HH:MM`` / ``HH:MM:SS`` / ISO date-time to minutes since midnight.

    Integers are interpreted as minutes already.  Booleans are rejected.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field} 不能是布尔值")
    if isinstance(value, int):
        if value < 0 or value >= 24 * 60:
            raise ValueError(f"{field} 分钟数超出当天范围: {value}")
        return value
    if value is None:
        raise ValueError(f"{field} 缺失")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} 为空")
    if "T" in text:
        text = text.split("T", 1)[1]
    elif " " in text:
        text = text.split(" ", 1)[1]
    parts = text.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        second = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError) as exc:
        raise ValueError(f"{field} 不是合法时间 HH:MM: {value!r}") from exc
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
        raise ValueError(f"{field} 时间越界: {value!r}")
    return hour * 60 + minute


def clock_label(minutes: int) -> str:
    minutes = int(minutes)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def interval_label(start_min: int, end_min: int) -> str:
    return f"{clock_label(start_min)}-{clock_label(end_min)}"


# ---------------------------------------------------------------------------
# directed travel graph with shortest (multi-hop) routes
# ---------------------------------------------------------------------------

class TravelGraph:
    """Directed all-pairs shortest travel times with route reconstruction."""

    def __init__(self, store_ids: list[str], edges: list[dict]):
        self.store_ids = list(dict.fromkeys(str(s) for s in store_ids))
        self.index = {s: i for i, s in enumerate(self.store_ids)}
        n = len(self.store_ids)
        self.dist = [[INF] * n for _ in range(n)]
        self.next_hop: list[list[int | None]] = [[None] * n for _ in range(n)]
        for i in range(n):
            self.dist[i][i] = 0
            self.next_hop[i][i] = i
        for edge in edges:
            a = str(edge["from_store_id"])
            b = str(edge["to_store_id"])
            if a not in self.index or b not in self.index:
                # Endpoints outside the known universe are added lazily by the
                # caller; here just skip (the engine builds the universe).
                continue
            minutes = int(edge["minutes"])
            if minutes < 0:
                raise ValueError("行车分钟数不能为负")
            i, j = self.index[a], self.index[b]
            if minutes < self.dist[i][j]:
                self.dist[i][j] = minutes
                self.next_hop[i][j] = j
        # Floyd-Warshall: waiting/transit through other stores is allowed.
        for k in range(n):
            dk = self.dist[k]
            nk = self.next_hop[k]
            for i in range(n):
                dik = self.dist[i][k]
                if dik >= INF:
                    continue
                di = self.dist[i]
                ni = self.next_hop[i]
                for j in range(n):
                    candidate = dik + dk[j]
                    if candidate < di[j]:
                        di[j] = candidate
                        ni[j] = ni[k] if ni[k] is not None else nk[j]

    def minutes(self, a: str, b: str) -> int | None:
        if a == b:
            return 0
        i = self.index.get(str(a))
        j = self.index.get(str(b))
        if i is None or j is None:
            return None
        value = self.dist[i][j]
        return None if value >= INF else value

    def route(self, a: str, b: str) -> list[str] | None:
        if a == b:
            return [str(a)]
        i = self.index.get(str(a))
        j = self.index.get(str(b))
        if i is None or j is None or self.dist[i][j] >= INF:
            return None
        hops: list[str] = []
        cur = i
        guard = 0
        while cur != j:
            nxt = self.next_hop[cur][j]
            if nxt is None:
                return None
            hops.append(self.store_ids[cur])
            cur = nxt
            guard += 1
            if guard > len(self.store_ids) + 1:
                return None
        hops.append(self.store_ids[j])
        return hops

    def matrix(self) -> dict[str, dict[str, int | None]]:
        return {a: {b: self.minutes(a, b) for b in self.store_ids}
                for a in self.store_ids}


# ---------------------------------------------------------------------------
# demand ordering
# ---------------------------------------------------------------------------

def demand_sort_key(d: dict) -> tuple:
    return (int(d["start_min"]), int(d["end_min"]), str(d.get("key", "")))


def _insert_pos(chain: list[dict], d: dict) -> int:
    key = demand_sort_key(d)
    # chain is kept sorted by the same key.
    lo, hi = 0, len(chain)
    while lo < hi:
        mid = (lo + hi) // 2
        if demand_sort_key(chain[mid]) < key:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _leg_failure(*, from_store: str, from_time: int, to_store: str,
                  to_start: int, graph: TravelGraph, demand_key: str,
                  phase: str) -> dict | None:
    """Check one move leg; return a failure dict when the box cannot arrive."""
    travel = graph.minutes(from_store, to_store)
    if travel is None:
        return {
            "key": demand_key, "reason": "NO_ROUTE", "phase": phase,
            "from_store_id": from_store, "to_store_id": to_store,
            "message": f"缺少从 {from_store} 到 {to_store} 的可达线路（不能跨店调度）",
        }
    arrival = from_time + travel
    if arrival > to_start:
        return {
            "key": demand_key, "reason": "ARRIVAL_TOO_LATE", "phase": phase,
            "from_store_id": from_store, "to_store_id": to_store,
            "travel_minutes": travel, "earliest_arrival_min": arrival,
            "slot_start_min": to_start, "slack_min": to_start - arrival,
            "message": (f"从 {from_store} 最早 {clock_label(from_time)} 出发，"
                       f"行车 {travel} 分钟，{clock_label(arrival)} 才能到 {to_store}，"
                       f"晚于时段开始 {clock_label(to_start)}"),
        }
    return None


# ---------------------------------------------------------------------------
# solver
# ---------------------------------------------------------------------------

def solve_schedule(*, boxes: list[dict], demands: list[dict],
                   graph: TravelGraph) -> dict:
    """Find a feasible assignment of every demand to a matching-type box.

    Fixed demands (``fixed=True`` with ``fixed_box``) are pinned first and their
    own chains are validated.  Flexible demands are placed by complete MRV
    backtracking.  The first deterministic solution is returned.

    Result::

        {"ok": bool, "boxes": [box view with ordered segments],
         "assignments": {demand_key: box_id}, "failures": [...]}
    """
    box_by_id: dict[str, dict] = {}
    for b in boxes:
        bid = str(b["box_id"])
        box_by_id[bid] = b  # registration upsert guarantees uniqueness

    failures: list[dict] = []
    chains: dict[str, list[dict]] = {bid: [] for bid in box_by_id}
    flexible: list[dict] = []

    for d in demands:
        if d.get("fixed"):
            bid = d.get("fixed_box")
            box = box_by_id.get(str(bid)) if bid is not None else None
            if box is None:
                failures.append({
                    "key": d.get("key"), "reason": "BOX_NOT_REGISTERED",
                    "fixed_box": bid,
                    "message": f"固定占用指定的箱号 {bid!r} 未在当日盘点登记",
                })
                continue
            if str(box.get("type")) != str(d.get("type")):
                failures.append({
                    "key": d.get("key"), "reason": "BOX_TYPE_MISMATCH",
                    "fixed_box": bid, "box_type": box.get("type"),
                    "required_type": d.get("type"),
                    "message": f"箱号 {bid} 类型 {box.get('type')} 与需求类型 {d.get('type')} 不符",
                })
                continue
            chains[str(bid)].append(d)
        else:
            flexible.append(d)

    # Validate every pre-pinned chain (home departure + adjacent fixed segments).
    for bid, chain in chains.items():
        chain.sort(key=demand_sort_key)
        box = box_by_id[bid]
        prev_store = str(box["start_store_id"])
        prev_time = int(box["earliest_departure_min"])
        for d in chain:
            err = _leg_failure(from_store=prev_store, from_time=prev_time,
                               to_store=str(d["store_id"]),
                               to_start=int(d["start_min"]), graph=graph,
                               demand_key=str(d.get("key")), phase="fixed_chain")
            if err:
                err["box_id"] = bid
                failures.append(err)
            prev_store = str(d["store_id"])
            prev_time = int(d["end_min"])

    if failures:
        return {"ok": False, "boxes": [], "assignments": {}, "failures": failures}

    def insertion_error(chain: list[dict], d: dict, box: dict) -> dict | None:
        pos = _insert_pos(chain, d)
        prev = chain[pos - 1] if pos > 0 else None
        nxt = chain[pos] if pos < len(chain) else None
        if prev is None:
            err = _leg_failure(
                from_store=str(box["start_store_id"]),
                from_time=int(box["earliest_departure_min"]),
                to_store=str(d["store_id"]), to_start=int(d["start_min"]),
                graph=graph, demand_key=str(d.get("key")), phase="first")
        else:
            err = _leg_failure(
                from_store=str(prev["store_id"]),
                from_time=int(prev["end_min"]),
                to_store=str(d["store_id"]), to_start=int(d["start_min"]),
                graph=graph, demand_key=str(d.get("key")), phase="between")
        if err:
            err["candidate_box"] = box["box_id"]
            return err
        if nxt is not None:
            err = _leg_failure(
                from_store=str(d["store_id"]), from_time=int(d["end_min"]),
                to_store=str(nxt["store_id"]), to_start=int(nxt["start_min"]),
                graph=graph, demand_key=str(d.get("key")), phase="before_next")
            if err:
                err["candidate_box"] = box["box_id"]
                return err
        return None

    by_key = {str(d["key"]): d for d in flexible}
    assignment: dict[str, str] = {}
    dead_end: dict | None = None
    nodes = 0
    NODE_BUDGET = 200_000

    def search(remaining: set[str]) -> bool:
        nonlocal dead_end, nodes
        nodes += 1
        if nodes > NODE_BUDGET:
            raise RuntimeError("toolbox scheduling search budget exhausted")
        if not remaining:
            return True
        # MRV: choose the unplaced demand with the fewest feasible boxes.
        choice_key: str | None = None
        choice_opts: list[str] | None = None
        for key in remaining:
            d = by_key[key]
            opts = []
            for box in box_by_id.values():
                if str(box.get("type")) != str(d.get("type")):
                    continue
                if insertion_error(chains[str(box["box_id"])], d, box) is None:
                    opts.append(str(box["box_id"]))
            if choice_opts is None or len(opts) < len(choice_opts) or (
                    len(opts) == len(choice_opts) and key < choice_key):
                choice_key = key
                choice_opts = sorted(opts)
                if not opts:
                    # Record a concrete contradiction for the error report.
                    d = by_key[key]
                    reasons = []
                    for box in box_by_id.values():
                        if str(box.get("type")) != str(d.get("type")):
                            continue
                        err = insertion_error(chains[str(box["box_id"])], d, box)
                        if err:
                            reasons.append({"box_id": box["box_id"], "reason": err["reason"],
                                            "message": err["message"]})
                    dead_end = {"key": key, "demand": _public_demand(d), "reasons": reasons}
                    return False
        d = by_key[choice_key]  # type: ignore[arg-type]
        for bid in choice_opts:  # type: ignore[union-attr]
            chain = chains[bid]
            pos = _insert_pos(chain, d)
            chain.insert(pos, d)
            assignment[str(d["key"])] = bid
            if search(remaining - {choice_key}):  # type: ignore[arg-type]
                return True
            chain.pop(pos)
            assignment.pop(str(d["key"]), None)
        return False

    ok = search(set(by_key)) if by_key else True

    if not ok:
        failures: list[dict] = []
        if dead_end is not None:
            reasons = dead_end.get("reasons") or []
            top = reasons[0] if reasons else {}
            failures.append({
                "key": dead_end.get("key"),
                "reason": top.get("reason", "NO_FEASIBLE_ASSIGNMENT"),
                "message": top.get("message")
                           or f"需求 {dead_end.get('key')} 无法排入任何同类型工具箱",
                "candidate_reasons": reasons,
                "demand": dead_end.get("demand"),
            })
        # Root-level diagnostics: demands that cannot fit even against fixed
        # chains alone (the common travel-too-tight / no-route case).
        for d in flexible:
            saw_feasible = False
            for box in box_by_id.values():
                if str(box.get("type")) != str(d.get("type")):
                    continue
                if insertion_error(chains[str(box["box_id"])], d, box) is None:
                    saw_feasible = True
                    break
            if not saw_feasible:
                failures.append({"key": str(d["key"]), "reason": "NO_BOX_CAN_SERVE",
                                 "message": f"需求 {d.get('key')}（{d.get('store_id')} "
                                            f"{clock_label(int(d['start_min']))}-"
                                            f"{clock_label(int(d['end_min']))}，类型 {d.get('type')}）"
                                            "在现有固定占用下没有任何同类型箱可按时完成",
                                 "demand": _public_demand(d)})
        if not failures:
            failures.append({"reason": "NO_FEASIBLE_ASSIGNMENT",
                             "message": "无法把全部工具箱需求排进同一份可行安排"})
        return {"ok": False, "boxes": [], "assignments": {}, "failures": failures}

    box_views = []
    fixed_box_ids: set[str] = set()
    for box in boxes:
        bid = str(box["box_id"])
        chain = sorted(chains[bid], key=demand_sort_key)
        segments = _chain_segments(box, chain, graph)
        fixed_count = sum(1 for d in chain if d.get("fixed"))
        if fixed_count:
            fixed_box_ids.add(bid)
        box_views.append({
            "box_id": bid,
            "type": str(box.get("type")),
            "start_store_id": str(box["start_store_id"]),
            "earliest_departure_min": int(box["earliest_departure_min"]),
            "earliest_departure": clock_label(int(box["earliest_departure_min"])),
            "segment_count": len(segments),
            "fixed_segment_count": fixed_count,
            "is_fixed": fixed_count > 0,
            "segments": segments,
        })
    return {
        "ok": True,
        "boxes": box_views,
        "assignments": dict(assignment),
        "fixed_box_ids": sorted(fixed_box_ids),
        "failures": [],
    }


def _public_demand(d: dict) -> dict:
    keep = ("key", "ref_type", "ref_id", "unit_index", "date", "store_id",
            "start_min", "end_min", "type", "fixed", "fixed_box", "voucher_id",
            "slot_id", "status", "note", "label")
    out = {k: d[k] for k in keep if k in d}
    if "start_min" in out:
        out["start"] = clock_label(int(out["start_min"]))
    if "end_min" in out:
        out["end"] = clock_label(int(out["end_min"]))
    return out


def _chain_segments(box: dict, chain: list[dict], graph: TravelGraph) -> list[dict]:
    segments: list[dict] = []
    prev_store = str(box["start_store_id"])
    prev_time = int(box["earliest_departure_min"])
    for d in chain:
        travel = graph.minutes(prev_store, str(d["store_id"])) or 0
        route = graph.route(prev_store, str(d["store_id"]))
        arrival = prev_time + travel
        seg = _public_demand(d)
        seg.update({
            "box_id": str(box["box_id"]),
            "start": clock_label(int(d["start_min"])),
            "end": clock_label(int(d["end_min"])),
            "earliest_arrival_min": arrival,
            "earliest_arrival": clock_label(arrival),
            "travel_minutes": travel,
            "route": route or [prev_store, str(d["store_id"])],
            "slack_min": int(d["start_min"]) - arrival,
            "departure_after_use_min": int(d["end_min"]),
            "departure_after_use": clock_label(int(d["end_min"])),
        })
        segments.append(seg)
        prev_store = str(d["store_id"])
        prev_time = int(d["end_min"])
    return segments


def schedule_to_by_box(plan: dict) -> dict[str, list[dict]]:
    return {b["box_id"]: b["segments"] for b in plan.get("boxes", [])}
