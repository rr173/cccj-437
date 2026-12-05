"""Pure-ish compliance and accounting rules.

All money amounts are Chinese yuan with two decimal places kept as floats for
the demo scale; the ledger itself stores the numbers as given by the scenario.
"""
from __future__ import annotations

from typing import Any

from .errors import Unprocessable


BENEFIT_DINING = "dining"            # 当天餐饮份额
BENEFIT_REPAIR = "local_repair"      # 只限当地修补份额


def money(x: float) -> float:
    return round(float(x) + 0.0, 2)


def get_market(state, market_id: str) -> dict:
    m = state.find("markets", "id", market_id)
    if not m:
        from .errors import NotFound

        raise NotFound("market", market_id)
    return m


def get_store(state, store_id: str) -> dict:
    s = state.find("stores", "id", store_id)
    if not s:
        from .errors import NotFound

        raise NotFound("store", store_id)
    return s


def get_slot(store: dict, slot_id: str) -> dict:
    for slot in store.get("slots", []):
        if slot["id"] == slot_id:
            return slot
    raise Unprocessable("SLOT_NOT_FOUND", f"门店 {store['id']} 没有时段 {slot_id}",
                        {"store_id": store["id"], "slot_id": slot_id})


def slot_used(state, store_id: str, slot_id: str, exclude_reservation_id: str | None = None) -> int:
    """Capacity occupied in a slot.

    Active reservations (held / confirmed) occupy capacity.  Migrated,
    cancelled and adjudicated-overturned reservations do not.  Adopted
    supplementary receipts are materialised as confirmed reservations too.
    """
    used = 0
    for r in state.data["reservations"]:
        if r.get("store_id") != store_id or r.get("slot_id") != slot_id:
            continue
        if exclude_reservation_id and r["id"] == exclude_reservation_id:
            continue
        if r.get("status") in ("held", "confirmed"):
            used += int(r.get("qty", 1))
    return used


def check_capacity(state, store: dict, slot: dict, qty: int,
                   exclude_reservation_id: str | None = None) -> None:
    used = slot_used(state, store["id"], slot["id"], exclude_reservation_id)
    if used + qty > int(slot["capacity"]):
        raise Unprocessable(
            "CAPACITY_EXCEEDED",
            f"时段 {slot['id']} 容量 {slot['capacity']}，已占 {used}，本次需要 {qty}",
            {"store_id": store["id"], "slot_id": slot["id"],
             "capacity": slot["capacity"], "used": used, "qty": qty})


def evaluate_compliance(state, *, voucher: dict, share: dict, store: dict, slot: dict,
                        rate: float | None = None, signed_at: str | None = None) -> dict:
    """Return a dict with ``ok`` and a list of failed checks.

    This is the single place that enforces 服务时间地点 / 券上权益约束 /
    门店时段补贴费率 / 份额上限.  It is used both at reservation and at
    investigation time (with the rate snapshotted on the receipt, i.e. the
    contract as it was at service time).
    """
    failures: list[dict] = []
    benefit = share["benefit"]
    rate = float(slot["rates"].get(benefit, 0) if rate is None else rate)

    # 1. 门店必须承接该权益，且发布了该时段的补贴费率。
    if benefit not in slot.get("rates", {}):
        failures.append({"code": "BENEFIT_NOT_ACCEPTED",
                         "message": f"门店 {store['id']} 的时段 {slot['id']} 不承接权益 {benefit}"})
    if rate <= 0:
        failures.append({"code": "RATE_MISSING", "message": "该时段没有有效的补贴费率"})

    # 2. 服务地点必须在券的市集范围。
    if store.get("market_id") not in voucher.get("market_scope", []):
        failures.append({"code": "MARKET_OUT_OF_SCOPE",
                         "message": f"门店所属市集 {store.get('market_id')} 不在券适用范围 {voucher.get('market_scope')}"})

    # 3. 服务时间必须落在券有效期内。
    day = slot.get("date", "")
    if voucher.get("valid_from") and day < voucher["valid_from"][:10]:
        failures.append({"code": "BEFORE_VALID_FROM", "message": f"服务日期 {day} 早于券生效日 {voucher['valid_from']}"})
    if voucher.get("valid_to") and day > voucher["valid_to"][:10]:
        failures.append({"code": "AFTER_VALID_TO", "message": f"服务日期 {day} 晚于券失效日 {voucher['valid_to']}"})

    # 4. 券上权益自身的组合约束。
    rules = share.get("rules", {}) or {}
    if rules.get("same_event_day"):
        event_day = voucher.get("event_date")
        if event_day and day != event_day:
            failures.append({"code": "SAME_DAY_RULE",
                             "message": f"餐饮份额仅限券活动当天 {event_day} 使用，实际时段日期 {day}"})
    if rules.get("local_only"):
        market = state.find("markets", "id", store.get("market_id"))
        locality_ok = bool(store.get("local_zone")) and (
            not voucher.get("locality") or not market or market.get("locality") == voucher["locality"])
        if not locality_ok:
            failures.append({"code": "LOCAL_ONLY_RULE",
                             "message": f"修补份额仅限 {voucher.get('locality', '当地')} 当地修补门店，"
                                        f"门店 local_zone={store.get('local_zone')}"})

    # 5. 签收时间（若给出）必须落在服务日期与时段窗口内。
    if signed_at:
        sign_day = signed_at[:10]
        if sign_day != day:
            failures.append({"code": "SIGNED_DATE_MISMATCH",
                             "message": f"签收日期 {sign_day} 与服务时段日期 {day} 不一致"})
        hm = signed_at[11:16]
        if slot.get("start") and slot.get("end") and not (slot["start"] <= hm <= slot["end"]):
            failures.append({"code": "SIGNED_OUT_OF_WINDOW",
                             "message": f"签收时间 {hm} 不在时段窗口 {slot['start']}-{slot['end']} 内"})

    # 6. 门店该时段费率不得超过份额上限（份额上限即合同担保的最高补助单价）。
    cap = float(share["unit_cap"])
    if rate > cap + 1e-9:
        failures.append({"code": "RATE_EXCEEDS_SHARE_CAP",
                         "message": f"门店时段补贴费率 {rate} 元超过份额上限 {cap} 元（该份额不合规）",
                         "details": {"rate": rate, "unit_cap": cap}})

    return {"ok": not failures, "failures": failures, "rate": money(rate),
            "unit_amount": money(rate)}


def compliance_or_raise(state, **kwargs) -> dict:
    result = evaluate_compliance(state, **kwargs)
    if not result["ok"]:
        first = result["failures"][0]
        raise Unprocessable(first["code"], first["message"], result)
    return result


# ---------------------------------------------------------------------------
# Fund source (share <-> funding contract) accounting
# ---------------------------------------------------------------------------

def source_bucket_balance(src: dict) -> float:
    """Remaining spendable retained money inside one share-source bucket.

    The issuance reservation ``reserved_max`` is the full maximum subsidy that
    must be retained.  Every paid payment debits the bucket immediately --
    including a later-overturned old row, whose paid amount keeps occupying the
    bucket until a recovery is actually received (``recovered`` only increases
    when cash comes back).  Earmarked same-source top-ups add to the bucket.
    """
    return money(float(src.get("reserved_max", 0))
                 + float(src.get("topup", 0))
                 + float(src.get("recovered", 0))
                 - float(src.get("paid_out", 0)))


CASH_KINDS = {"GUARANTEE", "TOPUP", "RECOVERY_IN", "PAY"}


def contract_cash_balance(contract: dict, ledger: list[dict]) -> float:
    """Real cash in the contract fund account.

    RESERVE / RESERVE_RELEASE rows are earmark occupation memos, not cash
    movements, and are excluded. PAY rows are stored negative; the funding
    entries are positive.
    """
    total = 0.0
    for e in ledger:
        if e.get("contract_id") != contract["id"]:
            continue
        if e.get("kind") not in CASH_KINDS:
            continue
        total += float(e.get("amount", 0))
    return money(total)


def contract_summary(state, contract: dict) -> dict:
    ledger = [e for e in state.data["ledger"] if e.get("contract_id") == contract["id"]]
    sources = [s for s in state.data["sources"] if s.get("contract_id") == contract["id"]]
    open_sources = [s for s in sources if s.get("status") == "open"]
    recoveries = [r for r in state.data["recoveries"] if r.get("contract_id") == contract["id"]]
    recovery_pending = money(sum(r["amount"] - r.get("recovered_amount", 0) for r in recoveries
                                 if r.get("status") != "recovered"))
    recovery_recovered = money(sum(r.get("recovered_amount", 0) for r in recoveries))
    reserved_open = money(sum(s["reserved_max"] for s in open_sources))
    source_bucket_left = money(sum(source_bucket_balance(s) for s in open_sources))
    paid_gross = money(sum(-e["amount"] for e in ledger if e.get("kind") == "PAY"))
    return {
        "id": contract["id"],
        "merchant": contract.get("merchant"),
        "guarantee_total": money(contract.get("guarantee_total", 0)),
        "coverage": contract.get("coverage", {}),
        "renewed_from": contract.get("renewed_from"),
        "cash_balance": contract_cash_balance(contract, state.data["ledger"]),
        "reserved_open_max": reserved_open,
        "source_bucket_remaining": source_bucket_left,
        "paid_gross_to_stores": paid_gross,
        "recovery_pending": recovery_pending,
        "recovery_recovered": recovery_recovered,
        "open_source_count": len(open_sources),
        "ledger": ledger,
    }


def subsidy_capacity_cents(source: dict, payments: list[dict],
                           ledger: list[dict] | None = None) -> int:
    """Integer cents of subsidy that may still be paid out under one source.

    This is the ordinary share-source bucket (``reserved_max + topup + recovered
    - paid_out``) converted to cents.  For legacy sources with no explicit
    ``paid_out`` field the paid payments on the same source are reconstructed
    from the payments collection.
    """
    ledger = ledger or []
    if "paid_out" in source:
        paid_cents = int(round(float(source.get("paid_out", 0)) * 100))
    else:
        paid_cents = sum(int(round(float(p.get("amount", 0)) * 100))
                         for p in payments
                         if p.get("source_id") == source.get("id")
                         and p.get("status") == "paid")
    total = (int(round(float(source.get("reserved_max", 0)) * 100))
             + int(round(float(source.get("topup", 0)) * 100))
             + int(round(float(source.get("recovered", 0)) * 100))
             - paid_cents)
    return total


def voucher_summary(state, voucher: dict) -> dict:
    vid = voucher["id"]
    holdings = [h for h in state.data["holdings"] if h["voucher_id"] == vid]
    advances = [a for a in state.data.get("advances", []) if a.get("voucher_id") == vid]
    return {
        "voucher": voucher,
        "shares": [sh for sh in voucher.get("shares", [])],
        "holdings": holdings,
        "sources": [s for s in state.data["sources"] if s["voucher_id"] == vid],
        "reservations": [r for r in state.data["reservations"] if r["voucher_id"] == vid],
        "receipts": [r for r in state.data["receipts"] if r["voucher_id"] == vid],
        "charges": [c for c in state.data["charges"] if c["voucher_id"] == vid],
        "payments": [p for p in state.data["payments"] if p["voucher_id"] == vid],
        "recoveries": [r for r in state.data["recoveries"] if r["voucher_id"] == vid],
        "splits": [s for s in state.data["splits"] if s["voucher_id"] == vid],
        "migrations": [m for m in state.data["migrations"] if m["voucher_id"] == vid],
        "investigations": [i for i in state.data["investigations"] if i["voucher_id"] == vid],
        "advances": advances,
    }
