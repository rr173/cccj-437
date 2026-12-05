"""Toolbox scheduling operations mixed into :class:`VoucherService`.

Persistence model (all inside ``state.data`` and atomically saved):

* ``toolbox_inventory`` — one row per (business date, box id): box type, home
  store and earliest departure time (the day's stocktake);
* ``travel_times`` — directed travel minutes per (date, from_store, to_store),
  incrementally registered and upserted; multi-hop shortest routes are computed
  by :mod:`voucher_service.toolbox`;
* ``toolbox_borrows`` — independent (non-voucher) borrows pinned to one concrete
  box and one explicit store/time interval.  These lock the box but never touch
  voucher share units or store slot capacity.

The live arrangement is always *derived* from the registrations plus the active
reservations/borrows, so a restart reproduces the same feasible plan
(deterministic solver).  Held voucher reservations contribute flexible demand;
confirmed toolbox reservations carry the actually reported ``toolbox_ids`` and
become fixed segments; investigation-adopted supplementary receipts are exempt
(``toolbox_exempt``) because a late report adds no toolbox occupancy.
"""
from __future__ import annotations

from typing import Any

from .errors import Conflict, NotFound, Unprocessable
from .rules import get_store
from .state import now_iso
from .toolbox import (
    TravelGraph,
    clock_label,
    parse_clock,
    solve_schedule,
)

# Slot/config keys accepted for the required toolbox type (the canonical key is
# ``toolbox_type``; the aliases keep the entry tolerant of operator payloads).
TYPE_KEYS = ("toolbox_type", "tool_type", "equipment_type", "device_type")
BOX_ID_KEYS = ("box_id", "toolbox_id", "id")
BOX_TYPE_KEYS = ("type", "toolbox_type", "tool_type", "equipment_type")
HOME_KEYS = ("start_store_id", "start_store", "home_store_id", "home_store",
             "from_store_id")
READY_KEYS = ("earliest_departure", "earliest_departure_time", "ready_at",
              "earliest_start", "departure_at", "ready_time")


def slot_toolbox_type(slot: dict | None) -> str | None:
    if not slot:
        return None
    for key in TYPE_KEYS:
        value = slot.get(key)
        if value:
            return str(value)
    toolbox = slot.get("toolbox")
    if isinstance(toolbox, dict):
        for key in TYPE_KEYS:
            if toolbox.get(key):
                return str(toolbox[key])
    elif isinstance(toolbox, str) and toolbox:
        return toolbox
    return None


class ToolboxOps:
    # ============================================================ collection
    def _tb_dates(self) -> list[str]:
        dates = set()
        for row in self.state.data.get("toolbox_inventory", []):
            dates.add(str(row.get("date")))
        for row in self.state.data.get("travel_times", []):
            dates.add(str(row.get("date")))
        for row in self.state.data.get("toolbox_borrows", []):
            dates.add(str(row.get("date")))
        return sorted(d for d in dates if d and d != "None")

    def _tb_find_box_row(self, date: str, box_id: str) -> dict | None:
        for row in self.state.data.get("toolbox_inventory", []):
            if str(row.get("date")) == str(date) and str(row.get("box_id")) == str(box_id):
                return row
        return None

    def _tb_box_row(self, date: str, box_id: str) -> dict:
        row = self._tb_find_box_row(date, box_id)
        if row is None:
            raise NotFound("toolbox", f"{date}/{box_id}")
        return row

    def _tb_store(self, store_id: str) -> dict:
        return get_store(self.state, str(store_id))

    def _tb_parse_box_payload(self, body: dict, *, date: str | None = None) -> dict:
        date = str(body.get("date") or date or "")
        if not date:
            raise Unprocessable("TOOLBOX_DATE_REQUIRED", "登记工具箱必须指定营业日 date")
        box_id = None
        for key in ("box_id", "toolbox_id"):
            if body.get(key) is not None:
                box_id = body[key]
                break
        if box_id is None and body.get("id") is not None:
            # REST-style payloads may name the operational box number as ``id``.
            box_id = body["id"]
        if box_id is None:
            raise Unprocessable("TOOLBOX_ID_REQUIRED", "登记工具箱必须给出箱号 box_id")
        ttype = None
        for key in BOX_TYPE_KEYS:
            if body.get(key):
                ttype = body[key]
                break
        if not ttype:
            raise Unprocessable("TOOLBOX_TYPE_REQUIRED",
                                 f"工具箱 {box_id} 必须登记类型 type（同类箱可互换）")
        home = None
        for key in HOME_KEYS:
            if body.get(key):
                home = body[key]
                break
        if not home:
            raise Unprocessable("TOOLBOX_HOME_REQUIRED",
                                 f"工具箱 {box_id} 必须登记起始门店 start_store_id")
        self._tb_store(home)
        ready_raw = None
        for key in READY_KEYS:
            if body.get(key) is not None:
                ready_raw = body[key]
                break
        if ready_raw is None:
            ready_raw = "00:00"
        try:
            ready_min = parse_clock(ready_raw, "最早可出发时间")
        except ValueError as exc:
            raise Unprocessable("TOOLBOX_TIME_INVALID", str(exc))
        return {
            "date": date,
            "box_id": str(box_id),
            "type": str(ttype),
            "start_store_id": str(home),
            "earliest_departure_min": ready_min,
            "earliest_departure": clock_label(ready_min),
            "note": str(body.get("note", "") or ""),
        }

    def _tb_parse_edge(self, body: dict) -> dict:
        date = str(body.get("date") or "")
        if not date:
            raise Unprocessable("TRAVEL_DATE_REQUIRED", "登记行车时间必须指定营业日 date")
        a = body.get("from_store_id") or body.get("from_store") or body.get("from")
        b = body.get("to_store_id") or body.get("to_store") or body.get("to")
        if not a or not b:
            raise Unprocessable("TRAVEL_ENDPOINTS_REQUIRED",
                                "行车时间必须给出 from_store_id 与 to_store_id")
        minutes = body.get("minutes", body.get("travel_minutes", body.get("duration")))
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            raise Unprocessable("TRAVEL_MINUTES_INVALID", f"行车分钟数必须是整数: {minutes!r}")
        if minutes < 0:
            raise Unprocessable("TRAVEL_MINUTES_INVALID", "行车分钟数不能为负")
        self._tb_store(a)
        self._tb_store(b)
        return {"date": date, "from_store_id": str(a), "to_store_id": str(b),
                "minutes": minutes}

    # ============================================================ registration
    def register_toolbox(self, body: dict) -> dict:
        """Register or update one box for a business day (upsert by date+box)."""
        with self.state.lock:
            info = self._tb_parse_box_payload(body)
            existing = self._tb_find_box_row(info["date"], info["box_id"])
            # Prospective feasibility: the new/updated day condition must still
            # leave every existing commitment schedulable (atomic registration).
            plan = self._toolbox_plan(
                info["date"], box_overrides={info["box_id"]: self._box_context(info)})
            if not plan["ok"]:
                self._raise_infeasible(info["date"], info["type"], plan,
                                       scope="toolbox_registration")
            if existing is None:
                row = {
                    "id": self.state.next_id("TBX"),
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                    **info,
                }
                self.state.data["toolbox_inventory"].append(row)
            else:
                existing.update(info)
                existing["updated_at"] = now_iso()
                row = existing
            self._save()
            return {"toolbox": row, "schedule": self._toolbox_schedule_locked(info["date"])}

    def register_travel_times(self, body: dict) -> dict:
        """Register one directed edge or a batch ``{date, edges: [...]}``."""
        with self.state.lock:
            raw_edges = body.get("edges")
            if raw_edges is None:
                raw_edges = [body]
            if not isinstance(raw_edges, list) or not raw_edges:
                raise Unprocessable("TRAVEL_EDGES_REQUIRED", "至少登记一条门店间行车时间")
            edges = [self._tb_parse_edge(e) for e in raw_edges]
            dates = {e["date"] for e in edges}
            if len(dates) != 1:
                raise Unprocessable("TRAVEL_DATE_MISMATCH", "一批行车时间必须属于同一个营业日")
            date = dates.pop()
            overrides = {(e["from_store_id"], e["to_store_id"]): e["minutes"] for e in edges}
            plan = self._toolbox_plan(date, edge_overrides=overrides)
            if not plan["ok"]:
                self._raise_infeasible(date, None, plan, scope="travel_registration")
            saved = []
            for edge in edges:
                existing = None
                for row in self.state.data["travel_times"]:
                    if (str(row.get("date")) == date
                            and row.get("from_store_id") == edge["from_store_id"]
                            and row.get("to_store_id") == edge["to_store_id"]):
                        existing = row
                        break
                if existing is None:
                    row = {"id": self.state.next_id("TT"), "created_at": now_iso(),
                           "updated_at": now_iso(), **edge}
                    self.state.data["travel_times"].append(row)
                else:
                    existing["minutes"] = edge["minutes"]
                    existing["updated_at"] = now_iso()
                    row = existing
                saved.append(row)
            self._save()
            return {"travel_times": saved, "schedule": self._toolbox_schedule_locked(date)}

    def register_toolbox_day(self, body: dict) -> dict:
        """Bulk-register a day's stocktake and directed travel matrix.

        Accepts ``{date, boxes|toolboxes|inventory: [...],
        travel|travel_times|routes|travel_matrix: [...|{a:{b:m}}]}``.
        The whole day is validated against all existing commitments before any
        row is written.
        """
        with self.state.lock:
            date = str(body.get("date") or "")
            if not date:
                raise Unprocessable("TOOLBOX_DATE_REQUIRED", "登记营业日安排必须给出 date")
            box_payloads = body.get("boxes")
            if box_payloads is None:
                box_payloads = body.get("toolboxes", body.get("inventory", []))
            if isinstance(box_payloads, dict):
                box_payloads = list(box_payloads.values())
            box_infos = [self._tb_parse_box_payload({**b, "date": date})
                         for b in (box_payloads or [])]
            edge_payloads = body.get("travel")
            if edge_payloads is None:
                edge_payloads = body.get("travel_times", body.get("routes", []))
            if _is_travel_matrix(edge_payloads):
                # Matrix form: {"ST-A": {"ST-B": 90}, ...}
                edge_payloads = [
                    {"date": date, "from_store_id": a, "to_store_id": b, "minutes": m}
                    for a, targets in edge_payloads.items()
                    for b, m in (targets or {}).items()
                ]
            edge_infos = [self._tb_parse_edge({**e, "date": date})
                          for e in (edge_payloads or [])]
            box_overrides = {info["box_id"]: self._box_context(info) for info in box_infos}
            edge_overrides = {(e["from_store_id"], e["to_store_id"]): e["minutes"]
                              for e in edge_infos}
            plan = self._toolbox_plan(date, box_overrides=box_overrides,
                                       edge_overrides=edge_overrides)
            if not plan["ok"]:
                self._raise_infeasible(date, None, plan, scope="day_registration")

            saved_boxes = []
            for info in box_infos:
                existing = self._tb_find_box_row(date, info["box_id"])
                if existing is None:
                    row = {"id": self.state.next_id("TBX"), "created_at": now_iso(),
                           "updated_at": now_iso(), **info}
                    self.state.data["toolbox_inventory"].append(row)
                else:
                    existing.update(info)
                    existing["updated_at"] = now_iso()
                    row = existing
                saved_boxes.append(row)
            saved_edges = []
            for edge in edge_infos:
                existing = None
                for row in self.state.data["travel_times"]:
                    if (str(row.get("date")) == date
                            and row.get("from_store_id") == edge["from_store_id"]
                            and row.get("to_store_id") == edge["to_store_id"]):
                        existing = row
                        break
                if existing is None:
                    row = {"id": self.state.next_id("TT"), "created_at": now_iso(),
                           "updated_at": now_iso(), **edge}
                    self.state.data["travel_times"].append(row)
                else:
                    existing["minutes"] = edge["minutes"]
                    existing["updated_at"] = now_iso()
                    row = existing
                saved_edges.append(row)
            self._save()
            return self.toolbox_day_detail(date)

    # ============================================================ borrows
    def register_toolbox_borrow(self, body: dict) -> dict:
        """Register an independent voucher-free borrow pinned to one box."""
        with self.state.lock:
            date = str(body.get("date") or "")
            if not date:
                raise Unprocessable("TOOLBOX_DATE_REQUIRED", "独立借用必须指定营业日 date")
            box_id = str(body.get("toolbox_id") or body.get("box_id") or "")
            if not box_id:
                raise Unprocessable("TOOLBOX_ID_REQUIRED", "独立借用必须指定具体箱号 toolbox_id")
            store_id = str(body.get("store_id") or "")
            if not store_id:
                raise Unprocessable("BORROW_STORE_REQUIRED", "独立借用必须指定门店 store_id")
            store = self._tb_store(store_id)
            box_row = self._tb_box_row(date, box_id)
            try:
                start_raw = body.get("start", body.get("start_time", body.get("start_min")))
                end_raw = body.get("end", body.get("end_time", body.get("end_min")))
                start_min = parse_clock(start_raw, "借用开始时间")
                end_min = parse_clock(end_raw, "借用结束时间")
            except ValueError as exc:
                raise Unprocessable("BORROW_TIME_INVALID", str(exc))
            if end_min <= start_min:
                raise Unprocessable("BORROW_INTERVAL_INVALID",
                                    "借用结束时间必须晚于开始时间",
                                    {"start": clock_label(start_min),
                                     "end": clock_label(end_min)})
            client_id = body.get("id")
            if client_id and self.state.find("toolbox_borrows", "id", str(client_id)):
                raise Conflict("DUPLICATE_ID", f"工具箱借用单 {client_id} 已存在")
            # Use a stable candidate key for the pre-write feasibility solve;
            # no sequence id is consumed until the whole order is accepted.
            demand = self._fixed_demand(
                key="CANDIDATE:toolbox-borrow", ref_type="borrow", ref_id=client_id or "candidate",
                date=date, store_id=store_id, start_min=start_min, end_min=end_min,
                ttype=str(box_row["type"]), fixed_box=box_id,
                status="active", note=str(body.get("note", "") or ""),
                store_name=store.get("name"))
            plan = self._toolbox_plan(date, extra_demands=[demand])
            if not plan["ok"]:
                self._raise_infeasible(date, str(box_row["type"]), plan,
                                       scope="independent_borrow")
            bid = str(client_id) if client_id else self.state.next_id("BRW")
            borrow = {
                "id": bid,
                "date": date,
                "toolbox_id": box_id,
                "toolbox_type": box_row["type"],
                "store_id": store_id,
                "store_name": store.get("name"),
                "start": clock_label(start_min),
                "end": clock_label(end_min),
                "start_min": start_min,
                "end_min": end_min,
                "note": str(body.get("note", "") or ""),
                "status": "active",  # active | cancelled
                "created_at": now_iso(),
                "cancelled_at": None,
            }
            self.state.data["toolbox_borrows"].append(borrow)
            self._save()
            return {"borrow": borrow, "schedule": self._toolbox_schedule_locked(date)}

    def cancel_toolbox_borrow(self, borrow_id: str) -> dict:
        with self.state.lock:
            borrow = self.state.get("toolbox_borrows", borrow_id)
            if borrow.get("status") != "active":
                raise Conflict("BORROW_NOT_ACTIVE",
                               f"借用单 {borrow_id} 状态为 {borrow.get('status')}")
            borrow["status"] = "cancelled"
            borrow["cancelled_at"] = now_iso()
            self._save()
            return {"borrow": borrow,
                    "schedule": self._toolbox_schedule_locked(borrow["date"])}

    def list_toolbox_borrows(self, date: str | None = None) -> dict:
        rows = self.state.data.get("toolbox_borrows", [])
        if date:
            rows = [b for b in rows if str(b.get("date")) == str(date)]
        return {"borrows": rows}

    def list_toolboxes(self, date: str | None = None) -> dict:
        rows = self.state.data.get("toolbox_inventory", [])
        if date:
            rows = [r for r in rows if str(r.get("date")) == str(date)]
        return {"toolboxes": rows}

    def list_travel_times(self, date: str | None = None) -> dict:
        rows = self.state.data.get("travel_times", [])
        if date:
            rows = [r for r in rows if str(r.get("date")) == str(date)]
        return {"travel_times": rows}

    # ============================================================ queries
    def list_toolbox_days(self) -> dict:
        days = []
        for date in self._tb_dates():
            inv = [r for r in self.state.data["toolbox_inventory"] if str(r.get("date")) == date]
            borrows = [b for b in self.state.data["toolbox_borrows"]
                       if str(b.get("date")) == date and b.get("status") == "active"]
            schedule = self._toolbox_schedule_locked(date)
            days.append({
                "date": date,
                "box_count": len(inv),
                "box_types": sorted({r.get("type") for r in inv}),
                "travel_edge_count": sum(
                    1 for e in self.state.data["travel_times"] if str(e.get("date")) == date),
                "active_borrow_count": len(borrows),
                "fixed_box_ids": schedule.get("fixed_box_ids", []),
                "schedule_ok": schedule.get("ok", False),
            })
        return {"days": days}

    def toolbox_day_detail(self, date: str) -> dict:
        date = str(date)
        inventory = [r for r in self.state.data["toolbox_inventory"]
                     if str(r.get("date")) == date]
        edges = [r for r in self.state.data["travel_times"] if str(r.get("date")) == date]
        borrows = [b for b in self.state.data["toolbox_borrows"]
                   if str(b.get("date")) == date]
        schedule = self._toolbox_schedule_locked(date)
        return {
            "date": date,
            "inventory": inventory,
            "travel_times": edges,
            "borrows": borrows,
            "schedule": schedule,
        }

    def toolbox_schedule(self, date: str, box_id: str | None = None) -> dict:
        with self.state.lock:
            return self._toolbox_schedule_locked(date, box_id=box_id)

    def _toolbox_schedule_locked(self, date: str, box_id: str | None = None) -> dict:
        date = str(date)
        plan = self._toolbox_plan(date)
        if not plan["ok"]:
            # Every committed write is gated, so reaching here means the
            # persisted day is internally inconsistent.
            raise Conflict("TOOLBOX_PLAN_INFEASIBLE",
                           f"营业日 {date} 当前占用无法排入可行工具箱安排",
                           {"failures": plan.get("failures", [])})
        boxes = plan["boxes"]
        if box_id:
            boxes = [b for b in boxes if b["box_id"] == str(box_id)]
        return {
            "date": date,
            "ok": True,
            "fixed_box_ids": plan.get("fixed_box_ids", []),
            "boxes": boxes,
            "assignments": plan.get("assignments", {}),
            "travel_matrix": plan.get("travel_matrix", {}),
        }

    def toolbox_overview(self) -> dict:
        """Compact per-day schedule summary for ``/report`` and integrity."""
        out = {}
        for date in self._tb_dates():
            plan = self._toolbox_plan(date)
            out[date] = {
                "ok": plan["ok"],
                "fixed_box_ids": plan.get("fixed_box_ids", []),
                "boxes": [{"box_id": b["box_id"], "type": b["type"],
                           "segments": len(b["segments"]),
                           "fixed_segments": b["fixed_segment_count"]}
                          for b in plan.get("boxes", [])],
                "failures": plan.get("failures", []),
            }
        return out

    # ============================================================ planning core
    @staticmethod
    def _box_context(info: dict) -> dict:
        return {
            "box_id": str(info["box_id"]),
            "type": str(info["type"]),
            "start_store_id": str(info["start_store_id"]),
            "earliest_departure_min": int(info.get("earliest_departure_min",
                                                    parse_clock(info.get("earliest_departure", "00:00")))),
        }

    def _toolbox_graph(self, date: str, box_overrides: dict | None,
                       edge_overrides: dict | None) -> tuple[TravelGraph, list[dict], list[dict]]:
        boxes: list[dict] = []
        seen: set[str] = set()
        for row in self.state.data.get("toolbox_inventory", []):
            if str(row.get("date")) != str(date):
                continue
            info = dict(row)
            if box_overrides and str(row["box_id"]) in box_overrides:
                info = dict(box_overrides[str(row["box_id"])])
            ctx = self._box_context(info)
            if ctx["box_id"] not in seen:
                boxes.append(ctx)
                seen.add(ctx["box_id"])
        for bid, ctx in (box_overrides or {}).items():
            if str(bid) not in seen:
                boxes.append(self._box_context(ctx))
                seen.add(str(bid))

        edges: list[dict] = []
        edge_keys: set[tuple[str, str]] = set()
        for row in self.state.data.get("travel_times", []):
            if str(row.get("date")) != str(date):
                continue
            key = (str(row["from_store_id"]), str(row["to_store_id"]))
            minutes = int(row["minutes"])
            if edge_overrides and key in edge_overrides:
                minutes = int(edge_overrides[key])
            edges.append({"from_store_id": key[0], "to_store_id": key[1], "minutes": minutes})
            edge_keys.add(key)
        for key, minutes in (edge_overrides or {}).items():
            if key not in edge_keys:
                edges.append({"from_store_id": str(key[0]), "to_store_id": str(key[1]),
                              "minutes": int(minutes)})

        store_ids = {b["start_store_id"] for b in boxes}
        for e in edges:
            store_ids.add(e["from_store_id"])
            store_ids.add(e["to_store_id"])
        graph = TravelGraph(sorted(store_ids), edges)
        return graph, boxes, edges

    def _fixed_demand(self, *, key, ref_type, ref_id, date, store_id,
                      start_min, end_min, ttype, fixed_box, status=None,
                      note="", store_name=None, **extra) -> dict:
        d = {
            "key": key, "ref_type": ref_type, "ref_id": ref_id, "unit_index": 0,
            "date": str(date), "store_id": str(store_id),
            "store_name": store_name, "start_min": int(start_min), "end_min": int(end_min),
            "type": str(ttype), "fixed": True, "fixed_box": str(fixed_box),
            "status": status, "note": note,
        }
        d.update(extra)
        return d

    def _reservation_demand(self, r: dict, slot: dict, ttype: str, unit_index: int,
                             *, fixed: bool, fixed_box: str | None = None) -> dict:
        store = None
        for s in self.state.data["stores"]:
            if s["id"] == r["store_id"]:
                store = s
                break
        d = {
            "key": f"RES:{r['id']}#{unit_index}",
            "ref_type": "reservation",
            "ref_id": r["id"],
            "unit_index": unit_index,
            "date": slot["date"],
            "store_id": r["store_id"],
            "store_name": store.get("name") if store else r["store_id"],
            "slot_id": slot["id"],
            "voucher_id": r.get("voucher_id"),
            "account_id": r.get("account_id"),
            "start_min": parse_clock(slot["start"], "时段开始"),
            "end_min": parse_clock(slot["end"], "时段结束"),
            "type": ttype,
            "fixed": fixed,
            "fixed_box": fixed_box,
            "status": r.get("status"),
            "qty": int(r.get("qty", 1)),
            "note": "已确认服务上报的实际箱号" if fixed else "待确认预约的可换箱需求",
        }
        return d

    def _toolbox_demands(self, date: str) -> list[dict]:
        demands: list[dict] = []
        for b in self.state.data.get("toolbox_borrows", []):
            if str(b.get("date")) != str(date) or b.get("status") != "active":
                continue
            box_row = self._tb_find_box_row(date, b["toolbox_id"])
            demands.append(self._fixed_demand(
                key=f"BRW:{b['id']}", ref_type="borrow", ref_id=b["id"], date=date,
                store_id=b["store_id"], start_min=int(b["start_min"]),
                end_min=int(b["end_min"]),
                ttype=(box_row["type"] if box_row else b.get("toolbox_type", "?")),
                fixed_box=b["toolbox_id"], status="active", note=b.get("note", ""),
                store_name=b.get("store_name")))
        for r in self.state.data["reservations"]:
            if r.get("status") not in ("held", "confirmed"):
                continue
            if r.get("toolbox_exempt"):
                # Adopted supplementary receipts are corrections only and add
                # no toolbox occupancy.
                continue
            store = None
            for s in self.state.data["stores"]:
                if s["id"] == r["store_id"]:
                    store = s
                    break
            if store is None:
                continue
            slot = None
            for sl in store.get("slots", []):
                if sl["id"] == r["slot_id"]:
                    slot = sl
                    break
            if slot is None:
                continue
            ttype = slot_toolbox_type(slot)
            if not ttype or str(slot.get("date")) != str(date):
                continue
            qty = int(r.get("qty", 1))
            pins = r.get("toolbox_ids")
            if not pins and r.get("toolbox_id"):
                pins = [r["toolbox_id"]]
            if r.get("status") == "confirmed" and pins:
                for i in range(qty):
                    pin = pins[i] if i < len(pins) else pins[-1]
                    demands.append(self._reservation_demand(
                        r, slot, ttype, i, fixed=True, fixed_box=str(pin)))
            else:
                for i in range(qty):
                    demands.append(self._reservation_demand(
                        r, slot, ttype, i, fixed=False))
        return demands

    def _toolbox_plan(self, date: str, *, extra_demands: list[dict] | None = None,
                      exclude_reservation_ids=(), box_overrides: dict | None = None,
                      edge_overrides: dict | None = None) -> dict:
        graph, boxes, _edges = self._toolbox_graph(date, box_overrides, edge_overrides)
        excl = {str(x) for x in (exclude_reservation_ids or [])}
        demands = [d for d in self._toolbox_demands(date)
                   if not (d["ref_type"] == "reservation" and d["ref_id"] in excl)]
        demands.extend(extra_demands or [])
        plan = solve_schedule(boxes=boxes, demands=demands, graph=graph)
        plan["travel_matrix"] = graph.matrix()
        return plan

    def _raise_infeasible(self, date: str, required_type: str | None, plan: dict,
                          *, scope: str) -> None:
        first = (plan.get("failures") or [{}])[0]
        message = first.get("message") or "全部占用无法由当日工具箱完成"
        raise Unprocessable(
            "TOOLBOX_SCHEDULE_INFEASIBLE",
            f"营业日 {date} 工具箱调度不可行（{scope}）：{message}",
            {"date": date, "scope": scope, "required_type": required_type,
             "failures": plan.get("failures", []),
             "fixed_box_ids": plan.get("fixed_box_ids", [])})

    # ------------------------------------------------- engine integration gates
    def toolbox_slot_type(self, slot: dict | None) -> str | None:
        return slot_toolbox_type(slot)

    def gate_reserve_toolbox(self, *, date: str, store_id: str, slot: dict,
                             qty: int) -> dict | None:
        """Whole-day feasibility for a new held reservation at a toolbox slot."""
        ttype = slot_toolbox_type(slot)
        if not ttype:
            return None
        demands = []
        for i in range(max(1, int(qty))):
            demands.append({
                "key": f"CANDIDATE:reserve#{i}", "ref_type": "reservation",
                "ref_id": None, "unit_index": i, "date": str(date),
                "store_id": str(store_id),
                "start_min": parse_clock(slot["start"], "时段开始"),
                "end_min": parse_clock(slot["end"], "时段结束"),
                "type": ttype, "fixed": False, "fixed_box": None,
                "status": "candidate", "note": "新预约（待确认，箱号未定）",
            })
        plan = self._toolbox_plan(str(date), extra_demands=demands)
        if not plan["ok"]:
            self._raise_infeasible(str(date), ttype, plan, scope="reservation")
        return plan

    def parse_confirm_toolbox_pins(self, body: dict, *, date: str,
                                   ttype: str, qty: int) -> list[str]:
        raw = body.get("toolbox_ids")
        if raw is None:
            raw = body.get("toolbox_id")
        if raw is None:
            raise Unprocessable(
                "TOOLBOX_ID_REQUIRED",
                f"该时段配置了工具箱类型 {ttype}，确认服务必须上报实际使用的箱号 "
                "toolbox_id；一份预约多份权益时用 toolbox_ids 给出每只箱号")
        if isinstance(raw, str):
            pins = [raw]
        elif isinstance(raw, list):
            pins = [str(x) for x in raw]
        else:
            raise Unprocessable("TOOLBOX_ID_INVALID", "toolbox_id 必须是箱号字符串或字符串列表")
        if len(pins) != int(qty):
            raise Unprocessable(
                "TOOLBOX_ID_COUNT_MISMATCH",
                f"预约份数 {qty} 需要 {qty} 只同类型工具箱，实际上报 {len(pins)} 个箱号",
                {"qty": qty, "reported": len(pins)})
        for pin in pins:
            row = self._tb_find_box_row(str(date), pin)
            if row is None:
                raise Unprocessable("TOOLBOX_NOT_REGISTERED",
                                     f"上报箱号 {pin} 未在营业日 {date} 的盘点中登记",
                                     {"date": str(date), "toolbox_id": pin})
            if str(row["type"]) != str(ttype):
                raise Unprocessable("TOOLBOX_TYPE_MISMATCH",
                                    f"箱号 {pin} 类型为 {row['type']}，时段要求 {ttype}",
                                    {"toolbox_id": pin, "box_type": row["type"],
                                     "required_type": ttype})
        return pins

    def gate_confirm_toolbox(self, res: dict, slot: dict, body: dict) -> list[str] | None:
        """Pin the actually reported boxes and re-check the whole day plan.

        Runs before any receipt/charge/payment is written.  On failure raises
        and the confirmation leaves no trace.
        """
        ttype = slot_toolbox_type(slot)
        if not ttype:
            return None
        date = str(slot["date"])
        qty = int(res.get("qty", 1))
        pins = self.parse_confirm_toolbox_pins(body, date=date, ttype=ttype, qty=qty)
        extras = []
        for i, pin in enumerate(pins):
            extras.append({
                "key": f"RES:{res['id']}#{i}", "ref_type": "reservation",
                "ref_id": res["id"], "unit_index": i, "date": date,
                "store_id": res["store_id"],
                "start_min": parse_clock(slot["start"], "时段开始"),
                "end_min": parse_clock(slot["end"], "时段结束"),
                "type": ttype, "fixed": True, "fixed_box": pin,
                "status": "confirmed", "note": "确认时上报的实际箱号",
            })
        plan = self._toolbox_plan(date, exclude_reservation_ids=[res["id"]],
                                  extra_demands=extras)
        if not plan["ok"]:
            self._raise_infeasible(date, ttype, plan, scope="confirmation")
        return pins

    def gate_migrate_toolbox(self, old: dict, target_store: dict, target_slot: dict,
                             qty: int) -> dict | None:
        """Judge migration by the post-release + post-occupy whole-day result."""
        ttype = slot_toolbox_type(target_slot)
        if not ttype:
            return None
        date = str(target_slot["date"])
        demands = []
        for i in range(max(1, int(qty))):
            demands.append({
                "key": f"CANDIDATE:migrate#{i}", "ref_type": "reservation",
                "ref_id": None, "unit_index": i, "date": date,
                "store_id": target_store["id"],
                "start_min": parse_clock(target_slot["start"], "时段开始"),
                "end_min": parse_clock(target_slot["end"], "时段结束"),
                "type": ttype, "fixed": False, "fixed_box": None,
                "status": "candidate", "note": "改迁后的新预约（待确认）",
            })
        # The old held demand is released (exclude its units on whichever date
        # the target day is); releasing a demand can never break its own day.
        plan = self._toolbox_plan(date, exclude_reservation_ids=[old["id"]],
                                  extra_demands=demands)
        if not plan["ok"]:
            self._raise_infeasible(date, ttype, plan, scope="migration")
        return plan


def _is_travel_matrix(payload) -> bool:
    """True for ``{from_store: {to_store: minutes}}`` matrix payloads."""
    if not isinstance(payload, dict) or not payload:
        return False
    return all(isinstance(targets, dict) for targets in payload.values())
