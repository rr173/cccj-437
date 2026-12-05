"""Receivable-subsidy advance (垫款) rules and data-model helpers.

Money on the new advance endpoints is **integer cents**; legacy records keep the
two-decimal float representation and are bridged with :func:`to_cents` /
:func:`from_cents`.

Concepts
--------
* ``lenders``            advance principals ("垫款方") and their cash balances.
* ``lender_fundings``    cash the lender puts into its own fund account.
* ``advances``           a signed order: one store, one lender, one or more lines.
    Each line splits a payment order (one subsidised service) into the part the
    lender advances now (``amount_cents``) and, when only part of a *paid* order
    was advanced, leaves the rest as the store's own residual (``store_balance``
    line).
* ``advance_receipts``   the cash the store receives on acceptance, plus the
    later recoup / return events, so finance can audit each step.
* ``store_dues``         what the store owes the lender once an overturned,
    unpaid subsidy (or the returned principal of an paid-but-overturned one)
    makes the advance repayable by the store instead of the guarantee source.
* ``store_repayments``   money the store actually pays the lender, allocated by
    the original advance line.
* ``payment_receipts``   per actual subsidy payment: amount, payee and the
    advance line(s) it clears.

The key invariant is that the subsidy of one source is at most
``reserved_max`` cents and every outstanding advance principal on that source
counts against it.  A payment settles from the source capacity by paying advance
principals first (in advance-acceptance order) and giving the residual to the
serving store.
"""
from __future__ import annotations

import json

from .errors import Conflict, Unprocessable

CENT = 100


# --------------------------------------------------------------- conversions
def to_cents(value) -> int:
    return int(round(float(value or 0) * CENT))


def from_cents(cents) -> float:
    return round(int(cents) / CENT, 2)


def parse_cents(value, field: str = "amount_cents", minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Unprocessable("BAD_AMOUNT", f"{field} 须以整数分表示（请求值 {value!r}）")
    if isinstance(value, float) and not float(value).is_integer():
        raise Unprocessable("BAD_AMOUNT", f"{field} 须为整数分，不能含小数分（请求值 {value!r}）")
    cents = int(value)
    if cents < minimum:
        raise Unprocessable("BAD_AMOUNT", f"{field} 必须是不小于 {minimum} 的整数分（请求值 {cents}）")
    return cents


def canonical(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ------------------------------------------------------------- lender cash
LENDER_CASH_KINDS = {
    "FUNDING_IN",           # 垫款方自有资金到账 (+)
    "ADVANCE_OUT",          # 受理垫款先付门店 (-)
    "RECOUP_IN",            # 补贴实际结算收回本金 (+)
    "RECOVERY_RETURN_OUT",  # 核销被推翻后向原担保来源返还已收本金 (-)
    "STORE_REPAY_IN",       # 门店偿还欠垫款方的本金 (+)
}


def lender_cash_balance(lender_id: str, ledger: list[dict]) -> int:
    total = 0
    for e in ledger:
        if e.get("lender_id") != lender_id:
            continue
        if e.get("kind") in LENDER_CASH_KINDS:
            total += int(e.get("amount_cents", 0))
    return total


# ------------------------------------------------------- advance line helpers
def iter_lines(state, *, payment_id: str | None = None,
               lender_id: str | None = None) -> list[dict]:
    """``(advance, item)`` pairs, filtered by payment and/or lender."""
    out: list[dict] = []
    for adv in state.data.get("advances", []):
        if lender_id and adv.get("lender_id") != lender_id:
            continue
        for item in adv.get("items", []):
            if payment_id and item.get("payment_id") != payment_id:
                continue
            out.append({"advance": adv, "item": item})
    return out


def line_outstanding_cents(item: dict) -> int:
    """Principal of one advance line still to be recovered from the subsidy.

    Only a line that is still ``outstanding`` counts.  Once it has been settled
    against the subsidy (or overturned / returned) it can never be recouped again.
    """
    if item.get("status") != "outstanding":
        return 0
    return max(0, int(item.get("amount_cents", 0))
               - int(item.get("recouped_cents", 0))
               - int(item.get("returned_cents", 0)))


def payment_advance_outstanding_cents(state, payment_id: str) -> int:
    return sum(line_outstanding_cents(ln["item"])
               for ln in iter_lines(state, payment_id=payment_id))


def outstanding_lines_for_payment(state, payment_id: str) -> list[dict]:
    return [ln for ln in iter_lines(state, payment_id=payment_id)
            if line_outstanding_cents(ln["item"]) > 0]


def source_outstanding_cents(state, source_id: str) -> int:
    """All outstanding advance principals charged against one source."""
    return sum(line_outstanding_cents(ln["item"])
               for ln in iter_lines(state)
               if ln["item"].get("source_id") == source_id)


def refresh_advance_status(advance: dict) -> None:
    items = advance.get("items", [])
    states = {i.get("status", "outstanding") for i in items}
    if not items:
        advance["status"] = "open"
    elif states <= {"settled"}:
        advance["status"] = "settled"
    elif states <= {"voided"}:
        advance["status"] = "voided"
    else:
        advance["status"] = "open"
