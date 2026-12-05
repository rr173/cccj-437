"""Receivable-subsidy advance (垫款) operations.

Held as a mixin so the core settlement engine stays readable.  All amounts on
the new advance interface are **integer cents**; legacy records keep two-decimal
floats and are bridged through :mod:`voucher_service.advance`.

Lifecycle
---------
1. ``create_lender`` / ``fund_lender``  register the advance principal and cash.
2. ``create_advance``  a store submits one order naming one lender and one or
   more of its own subsidy payment orders that are still payable or suspended,
   plus the principal to advance on each (partial amounts allowed).  Acceptance
   is all-or-nothing: every line must be eligible and the lender must be able to
   fund the whole order.  On success the lender pays the store up front and the
   store is recorded as having actually received the cash.
3. When the original system actually pays the subsidy, the source pays the
   advance principal(s) to the lender(s) first and only the residual balance to
   the serving store, always requiring the whole subsidy to be funded.
4. If a receipt is later overturned:
   * subsidy not yet paid -> the store immediately owes every lender principal;
   * subsidy already paid -> each actual recipient (lender / store) returns what
     it received, chunk by chunk.  A lender returning principal restores the
     source and, only when cash actually comes back, creates an equal store debt;
     the store returning its residual tail creates no advance debt.
5. ``create_store_repayment``  the store pays a lender back, allocated against
   the original advance lines and in chunks.
"""
from __future__ import annotations

from . import advance as adv
from .advance import (
    canonical,
    from_cents,
    iter_lines,
    line_outstanding_cents,
    outstanding_lines_for_payment,
    parse_cents,
    payment_advance_outstanding_cents,
    refresh_advance_status,
    source_outstanding_cents,
    to_cents,
)
from .errors import Conflict, NotFound, Unprocessable
from .rules import subsidy_capacity_cents
from .state import now_iso


class AdvanceOps:
    # ------------------------------------------------------------- utilities
    def _lender(self, lender_id: str) -> dict:
        if not lender_id:
            raise Unprocessable("LENDER_REQUIRED", "垫款单必须指定垫款方")
        return self.state.get("lenders", lender_id)

    def _lender_ledger(self, lender: dict, kind: str, amount_cents: int, ref_id: str,
                       note: str, extra: dict | None = None) -> dict:
        entry = {
            "id": self.state.next_id("ADL"),
            "at": now_iso(),
            "lender_id": lender["id"],
            "kind": kind,
            "amount_cents": int(amount_cents),
            "ref_type": "advance",
            "ref_id": ref_id,
            "note": note,
        }
        if extra:
            entry.update(extra)
        self.state.data["ledger"].append(entry)
        return entry

    def _lender_balance(self, lender: dict) -> int:
        return adv.lender_cash_balance(lender["id"], self.state.data["ledger"])

    def _pick_source(self, voucher_id: str, share_id: str) -> dict:
        rows = self.state.where("sources", voucher_id=voucher_id, share_id=share_id)
        if not rows:
            raise NotFound("share-source", f"{voucher_id}/{share_id}")
        for src in rows:
            if src.get("status") == "open":
                return src
        return rows[0]

    def _dedupe(self, collection: str, biz_id: str | None, fingerprint: str,
                replay_builder) -> dict | None:
        """Return the original result when ``biz_id`` repeats with same content."""
        if not biz_id:
            return None
        prior = self.state.find(collection, "biz_id", biz_id)
        if not prior:
            return None
        if prior.get("canonical") != fingerprint:
            raise Conflict("BIZ_ID_CONFLICT",
                           f"业务编号 {biz_id} 已用于另一笔内容不同的现金操作")
        return replay_builder(prior)

    def _find_line(self, advance_line_id: str) -> dict:
        for a in self.state.data["advances"]:
            for item in a.get("items", []):
                if item.get("id") == advance_line_id:
                    return item
        raise NotFound("advance-line", advance_line_id)

    def _advance_of_line(self, line: dict) -> dict | None:
        for a in self.state.data["advances"]:
            if any(i.get("id") == line.get("id") for i in a.get("items", [])):
                return a
        return None

    # -------------------------------------------------------------- lenders
    def create_lender(self, body: dict) -> dict:
        with self.state.lock:
            lid = body.get("id") or self.state.next_id("LEND")
            if self.state.find("lenders", "id", lid):
                raise Conflict("DUPLICATE_ID", f"垫款方 {lid} 已存在")
            lender = {
                "id": lid,
                "name": body.get("name", lid),
                "role": body.get("role", "advance_lender"),
                "created_at": now_iso(),
                "funding_total_cents": 0,
            }
            self.state.data["lenders"].append(lender)
            self._save()
            return self.lender_summary(lender)

    def fund_lender(self, lender_id: str, body: dict) -> dict:
        with self.state.lock:
            lender = self._lender(lender_id)
            cents = parse_cents(body.get("amount_cents"), "amount_cents")
            biz_id = body.get("biz_id")
            fingerprint = canonical({"lender_id": lender["id"], "amount_cents": cents})
            replay = self._dedupe(
                "lender_fundings", biz_id, fingerprint,
                lambda prior: {"funding": prior, "lender": self.lender_summary(lender),
                               "replayed": True})
            if replay is not None:
                return replay
            funding = {
                "id": self.state.next_id("LF"),
                "lender_id": lender["id"],
                "amount_cents": cents,
                "biz_id": biz_id,
                "canonical": fingerprint,
                "note": body.get("note", "垫款方自有资金到账"),
                "created_at": now_iso(),
            }
            self.state.data["lender_fundings"].append(funding)
            lender["funding_total_cents"] = int(lender.get("funding_total_cents", 0)) + cents
            self._lender_ledger(lender, "FUNDING_IN", cents, funding["id"], funding["note"])
            self._save()
            return {"funding": funding, "lender": self.lender_summary(lender),
                    "replayed": False}

    def list_lenders(self) -> dict:
        return {"lenders": [self.lender_summary(l) for l in self.state.data["lenders"]]}

    def lender_summary(self, lender: dict) -> dict:
        advanced = recouped = returned = to_recoup = 0
        for a in self.state.data["advances"]:
            if a["lender_id"] != lender["id"]:
                continue
            for item in a.get("items", []):
                if item.get("status") != "voided":
                    advanced += int(item.get("amount_cents", 0))
                recouped += int(item.get("recouped_cents", 0))
                returned += int(item.get("returned_cents", 0))
                to_recoup += line_outstanding_cents(item)
        dues = [d for d in self.state.data["store_dues"] if d["lender_id"] == lender["id"]]
        owed = sum(max(0, int(d["amount_cents"]) - int(d.get("repaid_cents", 0))
                       - int(d.get("waived_cents", 0))) for d in dues)
        return {
            "id": lender["id"],
            "name": lender.get("name"),
            "role": lender.get("role"),
            "balance_cents": self._lender_balance(lender),
            "funding_total_cents": int(lender.get("funding_total_cents", 0)),
            "advanced_out_cents": advanced,
            "recouped_cents": recouped,
            "returned_to_source_cents": returned,
            "outstanding_to_recoup_cents": to_recoup,
            "store_owed_to_lender_cents": owed,
            "created_at": lender.get("created_at"),
            "ledger": [e for e in self.state.data["ledger"] if e.get("lender_id") == lender["id"]],
        }

    # ------------------------------------------------------- advance acceptance
    def list_payment_orders(self, store_id: str | None = None) -> dict:
        """Subsidy payment orders a store may still advance."""
        out = []
        for pay in self.state.data["payments"]:
            if pay.get("status") not in ("payable", "suspended"):
                continue
            if store_id and pay.get("payee_store_id") != store_id:
                continue
            charge = self.state.find("charges", "id", pay.get("charge_id"))
            if charge is None or charge.get("status") != "effective":
                continue
            subsidy = to_cents(pay.get("amount"))
            already = payment_advance_outstanding_cents(self.state, pay["id"])
            out.append({
                "payment_id": pay["id"],
                "voucher_id": pay.get("voucher_id"),
                "share_id": pay.get("share_id"),
                "source_id": pay.get("source_id"),
                "payee_store_id": pay.get("payee_store_id"),
                "status": pay.get("status"),
                "subsidy_cents": subsidy,
                "advanced_cents": already,
                "advanceable_cents": max(0, subsidy - already),
                "blocked_reason": pay.get("blocked_reason"),
            })
        return {"payment_orders": out}

    def create_advance(self, body: dict) -> dict:
        with self.state.lock:
            store_id = body.get("store_id")
            lender = self._lender(body.get("lender_id"))
            biz_id = body.get("biz_id")
            raw_items = body.get("items") or []
            if not raw_items:
                raise Unprocessable("EMPTY_ADVANCE", "垫款单至少需要一笔待垫补贴")
            fingerprint = canonical({
                "store_id": store_id, "lender_id": lender["id"],
                "items": sorted([{"payment_id": it.get("payment_id"),
                                  "amount_cents": it.get("amount_cents")} for it in raw_items],
                                key=lambda x: (str(x["payment_id"]), str(x["amount_cents"]))),
            })
            replay = self._dedupe(
                "advances", biz_id, fingerprint,
                lambda prior: {"advance": prior,
                               "store_receipts": self._advance_receipts(prior["id"]),
                               "replayed": True})
            if replay is not None:
                return replay

            plan: list[dict] = []
            total = 0
            per_payment: dict[str, int] = {}
            listed_payments: set[str] = set()
            for raw in raw_items:
                pay = self.state.get("payments", raw.get("payment_id"))
                cents = parse_cents(raw.get("amount_cents"), "amount_cents")
                if pay["id"] in listed_payments:
                    raise Unprocessable("DUPLICATE_ADVANCE_LINE",
                                        f"同一垫款单不能重复列出付款单 {pay['id']}")
                listed_payments.add(pay["id"])
                if pay.get("status") not in ("payable", "suspended"):
                    raise Unprocessable(
                        "ADVANCE_PAYMENT_NOT_ELIGIBLE",
                        f"付款单 {pay['id']} 状态为 {pay.get('status')}，只有仍待支付"
                        f"（payable）或因资金不足挂起（suspended）的补贴可以垫款")
                if store_id and pay.get("payee_store_id") != store_id:
                    raise Unprocessable("STORE_MISMATCH",
                                        f"付款单 {pay['id']} 的收款门店为 {pay.get('payee_store_id')}，"
                                        f"与垫款门店 {store_id} 不一致")
                voucher = self._voucher(pay["voucher_id"])
                if voucher["status"] == "closed":
                    raise Conflict("VOUCHER_CLOSED", f"券 {voucher['id']} 已关闭，不能垫款")
                self._share(voucher, pay["share_id"])
                charge = self.state.find("charges", "id", pay.get("charge_id"))
                if charge is None or charge.get("status") != "effective":
                    raise Unprocessable(
                        "ADVANCE_PAYMENT_NOT_ELIGIBLE",
                        f"付款单 {pay['id']} 对应的有效服务计费已被推翻，不能垫款")
                source = self._pick_source(voucher["id"], pay["share_id"])
                if source.get("status") != "open":
                    raise Conflict("SOURCE_CLOSED", f"份额来源 {source['id']} 已关闭，不能垫款")
                per_payment[pay["id"]] = per_payment.get(pay["id"], 0) + cents
                plan.append({"pay": pay, "cents": cents, "source": source})
                total += cents

            # Every listed subsidy may be shared by several lenders but the total
            # advanced principal still outstanding against it may never exceed
            # the subsidy amount itself.
            for pay_id, add in per_payment.items():
                pay = self.state.get("payments", pay_id)
                subsidy = to_cents(pay.get("amount"))
                already = payment_advance_outstanding_cents(self.state, pay_id)
                if already + add > subsidy + 1e-9:
                    raise Unprocessable(
                        "ADVANCE_SUBSIDY_CAP_EXCEEDED",
                        f"付款单 {pay_id} 的补贴金额 {from_cents(subsidy)} 元，"
                        f"已登记未结垫款本金 {from_cents(already)} 元，"
                        f"本单再垫 {from_cents(add)} 元超出该笔补贴金额",
                        {"payment_id": pay_id, "subsidy_cents": subsidy,
                         "already_advanced_cents": already, "requested_cents": add})
            by_source: dict[str, int] = {}
            for p in plan:
                by_source[p["source"]["id"]] = by_source.get(p["source"]["id"], 0) + p["cents"]
            for sid, add in by_source.items():
                src = self.state.get("sources", sid)
                reserved = to_cents(src.get("reserved_max"))
                at_risk = source_outstanding_cents(self.state, sid)
                if at_risk + add > reserved + 1e-9:
                    raise Unprocessable(
                        "ADVANCE_SUBSIDY_CAP_EXCEEDED",
                        f"份额来源 {sid} 的最高补贴 {from_cents(reserved)} 元，"
                        f"已登记未结垫款本金 {from_cents(at_risk)} 元，"
                        f"本单再垫 {from_cents(add)} 元超出",
                        {"source_id": sid, "subsidy_cents": reserved,
                         "already_advanced_cents": at_risk, "requested_cents": add})

            balance = self._lender_balance(lender)
            if balance < total:
                raise Unprocessable(
                    "INSUFFICIENT_LENDER_FUNDS",
                    f"垫款方 {lender['id']} 可用资金 {from_cents(balance)} 元，"
                    f"本单需垫 {from_cents(total)} 元，整单不予受理",
                    {"lender_id": lender["id"], "available_cents": balance,
                     "required_cents": total})

            # ---- apply phase: every gate has passed -----------------------
            adv_id = self.state.next_id("ADV")
            advance = {
                "id": adv_id,
                "store_id": store_id,
                "lender_id": lender["id"],
                "biz_id": biz_id,
                "canonical": fingerprint,
                "status": "open",
                "total_cents": total,
                "source_id": (plan[0]["source"]["id"] if len(by_source) == 1 else "MULTI"),
                "created_at": now_iso(),
                "items": [],
            }
            receipts: list[dict] = []
            for p in plan:
                pay = p["pay"]
                source = p["source"]
                cents = p["cents"]
                line = {
                    "id": f"{adv_id}-{len(advance['items']) + 1:02d}",
                    "payment_id": pay["id"],
                    "amount_cents": cents,
                    "status": "outstanding",
                    "recouped_cents": 0,
                    "returned_cents": 0,
                    "recovered_cents": 0,
                    "store_repaid_cents": 0,
                    "source_id": source["id"],
                    "contract_id": source.get("contract_id"),
                    "charge_id": pay.get("charge_id"),
                    "receipt_id": pay.get("receipt_id"),
                    "voucher_id": pay.get("voucher_id"),
                    "share_id": pay.get("share_id"),
                    "due_id": None,
                    "recoup_receipt_ids": [],
                    "created_at": now_iso(),
                }
                advance["items"].append(line)
                pay["advance_payment"] = True
                pay.setdefault("advance_ids", []).append(adv_id)
                source["advance_charged_cents"] = int(source.get("advance_charged_cents", 0)) + cents
                rc = {
                    "id": self.state.next_id("STR"),
                    "advance_id": adv_id,
                    "advance_line_id": line["id"],
                    "payment_id": pay["id"],
                    "voucher_id": pay.get("voucher_id"),
                    "share_id": pay.get("share_id"),
                    "store_id": store_id,
                    "lender_id": lender["id"],
                    "amount_cents": cents,
                    "kind": "advance_paid",
                    "at": now_iso(),
                    "note": "受理垫款即从垫款方扣款并记为门店实收",
                }
                self.state.data["advance_receipts"].append(rc)
                receipts.append(rc)
            self._lender_ledger(lender, "ADVANCE_OUT", -total, adv_id,
                                 f"垫款方 {lender['id']} 先付门店 {store_id} {from_cents(total)} 元")
            self.state.data["advances"].append(advance)
            self._save()
            return {"advance": advance, "lender": self.lender_summary(lender),
                    "store_receipts": receipts, "replayed": False}

    def _advance_receipts(self, adv_id: str) -> list[dict]:
        return [r for r in self.state.data["advance_receipts"] if r.get("advance_id") == adv_id]

    def list_advances(self) -> dict:
        return {"advances": self.state.data["advances"]}

    def get_advance(self, adv_id: str) -> dict:
        a = self.state.get("advances", adv_id)
        return {
            "advance": a,
            "store_receipts": self._advance_receipts(adv_id),
            "lines": [dict(item, advance_id=a["id"], lender_id=a["lender_id"])
                      for item in a.get("items", [])],
        }

    # ------------------------------------------------ subsidy settlement
    def settle_payment_with_advances(self, pay: dict, source: dict) -> dict | None:
        """Settle one subsidy that carries advance principals.

        The original rule still holds: the **whole** subsidy must be fundable
        from the source before any of it moves.  If so, principals are paid to
        their lenders in advance-acceptance order, and only the residual goes to
        the serving store.  Returns the payment receipt, or ``None`` on shortfall
        (the caller then suspends the order and no advance is deemed recouped).
        """
        lines = outstanding_lines_for_payment(self.state, pay["id"])
        subsidy = to_cents(pay.get("amount"))
        capacity = subsidy_capacity_cents(source, self.state.data["payments"],
                                           self.state.data["ledger"])
        if not lines:
            # An advance was recorded and then overturned before payment: the
            # order itself is void and is never settled.
            return None
        if capacity + 1e-9 < subsidy:
            return None
        entries: list[dict] = []
        recouped = 0
        for ln in sorted(lines, key=lambda x: (x["advance"].get("created_at", ""),
                                               x["item"]["id"])):
            item = ln["item"]
            lender = self._lender(ln["advance"]["lender_id"])
            amt = line_outstanding_cents(item)
            if amt <= 0:
                continue
            item["recouped_cents"] = int(item.get("recouped_cents", 0)) + amt
            item["status"] = "settled"
            self._lender_ledger(lender, "RECOUP_IN", amt, pay["id"],
                                f"补贴实际结算，从垫款本金收回 {from_cents(amt)} 元")
            self._ledger(pay["contract_id"], "PAY", -from_cents(amt), "payment", pay["id"],
                         f"补贴结算：向垫款方 {lender['id']} 付还垫款本金",
                         {"dimension": "advance_recoup", "lender_id": lender["id"],
                          "advance_id": ln["advance"]["id"], "advance_line_id": item["id"]})
            refresh_advance_status(ln["advance"])
            recouped += amt
            entries.append({
                "type": "recoup",
                "payee_lender_id": lender["id"],
                "amount_cents": amt,
                "advance_id": ln["advance"]["id"],
                "advance_line_id": item["id"],
                "source_id": source["id"],
            })
        tail = subsidy - recouped
        if tail > 0:
            self._ledger(pay["contract_id"], "PAY", -from_cents(tail), "payment", pay["id"],
                         f"补贴结算：余额付给履约门店 {pay.get('payee_store_id')}",
                         {"dimension": "store_tail"})
            entries.append({
                "type": "store",
                "payee_store_id": pay.get("payee_store_id"),
                "amount_cents": tail,
                "advance_id": None,
                "advance_line_id": None,
                "source_id": source["id"],
            })
        source["paid_out"] = round(
            (int(round(float(source.get("paid_out", 0)) * 100)) + subsidy) / 100, 2)
        pay["status"] = "paid"
        pay["paid_at"] = now_iso()
        pay["blocked_reason"] = None
        pay["advance_payment"] = True
        pay["settled_cents"] = subsidy
        pay["attempts"].append({"at": now_iso(), "result": "paid",
                                "amount": from_cents(subsidy),
                                "advance_recouped_cents": recouped,
                                "store_tail_cents": tail})
        receipt = {
            "id": self.state.next_id("PRC"),
            "payment_id": pay["id"],
            "voucher_id": pay.get("voucher_id"),
            "share_id": pay.get("share_id"),
            "source_id": source["id"],
            "contract_id": source.get("contract_id"),
            "charge_id": pay.get("charge_id"),
            "receipt_id": pay.get("receipt_id"),
            "payee_store_id": pay.get("payee_store_id"),
            "total_cents": subsidy,
            "recouped_cents": recouped,
            "store_cents": tail,
            "entries": entries,
            "at": now_iso(),
        }
        self.state.data["payment_receipts"].append(receipt)
        pay.setdefault("settlement_receipt_ids", []).append(receipt["id"])
        return receipt

    def payment_settlement_receipt(self, pay: dict) -> dict | None:
        for r in self.state.data.get("payment_receipts", []):
            if r.get("payment_id") == pay["id"]:
                return r
        return None

    def payment_receipt(self, pid: str) -> dict:
        pay = self.state.get("payments", pid)
        lines = [dict(ln["item"], advance_id=ln["advance"]["id"],
                      lender_id=ln["advance"]["lender_id"])
                 for ln in iter_lines(self.state, payment_id=pid)]
        return {
            "payment": pay,
            "settlement_receipt": self.payment_settlement_receipt(pay),
            "advance_lines": lines,
            "store_receipts": [r for r in self.state.data["advance_receipts"]
                               if r.get("payment_id") == pid],
        }

    def list_payment_receipts(self) -> dict:
        return {"payment_receipts": self.state.data["payment_receipts"]}

    def record_payment_receipt(self, pid: str, body: dict) -> dict:
        """Trigger an actual subsidy payment (ordinary or advance-linked).

        This is the original system paying the subsidy.  It is idempotent by
        ``biz_id`` and returns the per-payment receipt so finance can see each
        actual recipient and the advance line(s) it cleared.
        """
        with self.state.lock:
            pay = self.state.get("payments", pid)
            biz_id = body.get("biz_id")
            material = {k: v for k, v in body.items() if k != "biz_id"}
            fingerprint = canonical({"payment_id": pid, "request": material})
            replay = self._dedupe(
                "payment_receipt_ops", biz_id, fingerprint,
                lambda prior: {"payment": self.state.get("payments", prior["payment_id"]),
                               "receipt": self.payment_settlement_receipt(
                                   self.state.get("payments", prior["payment_id"])) or {},
                               "replayed": True})
            if replay is not None:
                return replay
            if pay.get("status") == "paid":
                return {"payment": pay,
                        "receipt": self.payment_settlement_receipt(pay) or {},
                        "replayed": True}
            self.pay_payment(pid)  # may raise FUNDS_OCCUPIED and suspend
            if biz_id:
                self.state.data.setdefault("payment_receipt_ops", []).append({
                    "biz_id": biz_id, "payment_id": pid, "canonical": fingerprint,
                    "created_at": now_iso()})
            self._save()
            return {"payment": self.state.get("payments", pid),
                    "receipt": self.payment_settlement_receipt(self.state.get("payments", pid)) or {},
                    "replayed": False}

    # ------------------------------------------------ investigation: overturn
    def payment_has_advances(self, pay: dict) -> bool:
        return any(ln for ln in iter_lines(self.state, payment_id=pay["id"]))

    def overturn_payment(self, pay: dict, inv_id: str) -> dict:
        """Apply an overturned receipt to the payment's advances.

        Returns ``{"recoveries": [...], "store_dues": [...], "mode": ...}`` and
        updates the payment / advance line statuses in place.
        """
        recoveries: list[dict] = []
        dues: list[dict] = []
        if pay.get("status") == "paid":
            receipt = self.payment_settlement_receipt(pay)
            if receipt is None:
                # Legacy paid payment: recovered from the store as before.
                recoveries.append(self._recovery_record(
                    pay, inv_id, recipient="store", store_id=pay.get("payee_store_id"),
                    amount_cents=to_cents(pay.get("amount")), reason="duplicate_overturn"))
                pay["settlement_state"] = "recovery_pending"
                return {"recoveries": recoveries, "store_dues": dues,
                        "mode": "legacy_store"}
            for entry in receipt.get("entries", []):
                if entry["type"] == "recoup" and entry["amount_cents"] > 0:
                    recoveries.append(self._recovery_record(
                        pay, inv_id, recipient="lender",
                        store_id=pay.get("payee_store_id"),
                        lender_id=entry["payee_lender_id"],
                        advance_id=entry.get("advance_id"),
                        advance_line_id=entry.get("advance_line_id"),
                        amount_cents=entry["amount_cents"], reason="advance_overturn"))
                elif entry["type"] == "store" and entry["amount_cents"] > 0:
                    recoveries.append(self._recovery_record(
                        pay, inv_id, recipient="store",
                        store_id=entry["payee_store_id"],
                        amount_cents=entry["amount_cents"], reason="duplicate_overturn"))
            pay["settlement_state"] = "recovery_pending"
            return {"recoveries": recoveries, "store_dues": dues, "mode": "paid_advance"}
        # Subsidy not yet actually paid: the store already holds the advance
        # cash, so it immediately owes each lender the principal.
        pay["status"] = "void"
        pay["void_reason"] = "overturned_before_payment"
        pay["voided_by"] = inv_id
        for ln in iter_lines(self.state, payment_id=pay["id"]):
            item = ln["item"]
            if item.get("status") in ("voided", "settled"):
                continue
            principal = line_outstanding_cents(item)
            if principal <= 0:
                continue
            item["status"] = "overturned"
            due = {
                "id": self.state.next_id("DUET"),
                "store_id": ln["advance"].get("store_id"),
                "lender_id": ln["advance"]["lender_id"],
                "advance_id": ln["advance"]["id"],
                "advance_line_id": item["id"],
                "payment_id": pay["id"],
                "voucher_id": pay.get("voucher_id"),
                "share_id": pay.get("share_id"),
                "amount_cents": principal,
                "repaid_cents": 0,
                "waived_cents": 0,
                "status": "outstanding",
                "reason": "overturned_unpaid",
                "created_at": now_iso(),
            }
            self.state.data["store_dues"].append(due)
            item["due_id"] = due["id"]
            refresh_advance_status(ln["advance"])
            dues.append(due)
        return {"recoveries": recoveries, "store_dues": dues, "mode": "unpaid_advance"}

    def _recovery_record(self, pay: dict, inv_id: str, *, recipient: str,
                         store_id: str | None, amount_cents: int,
                         lender_id: str | None = None, advance_id: str | None = None,
                         advance_line_id: str | None = None, reason: str) -> dict:
        rec = {
            "id": self.state.next_id("RCV"),
            "voucher_id": pay.get("voucher_id"),
            "investigation_id": inv_id,
            "source_id": pay.get("source_id"),
            "contract_id": pay.get("contract_id"),
            "payment_id": pay["id"],
            "receipt_id": pay.get("receipt_id"),
            "store_id": store_id,
            "recipient": recipient,
            "lender_id": lender_id,
            "advance_id": advance_id,
            "advance_line_id": advance_line_id,
            "amount": from_cents(amount_cents),
            "amount_cents": amount_cents,
            "recovered_amount": 0.0,
            "recovered_cents": 0,
            "status": "pending",
            "reason": reason,
            "created_at": now_iso(),
        }
        self.state.data["recoveries"].append(rec)
        return rec

    # ------------------------------------------------ lender recovery returns
    def apply_lender_recovery(self, rec: dict, cents: int) -> dict:
        """A lender actually returns principal it received for an overturned
        subsidy.  Its own fund account is debited; the source is made whole by
        the caller; and *now* the store owes the lender the same amount."""
        lender = self._lender(rec["lender_id"])
        balance = self._lender_balance(lender)
        if balance < cents:
            raise Unprocessable(
                "INSUFFICIENT_LENDER_FUNDS",
                f"垫款方 {lender['id']} 可用资金 {from_cents(balance)} 元，"
                f"不足以返还 {from_cents(cents)} 元",
                {"lender_id": lender["id"], "available_cents": balance,
                 "required_cents": cents})
        self._lender_ledger(lender, "RECOVERY_RETURN_OUT", -cents, rec["id"],
                            f"核销被推翻，向原担保来源返还补贴本金 {from_cents(cents)} 元")
        line = self._find_line(rec["advance_line_id"])
        line["returned_cents"] = int(line.get("returned_cents", 0)) + cents
        advance = self._advance_of_line(line)
        if advance:
            refresh_advance_status(advance)
        due = {
            "id": self.state.next_id("DUET"),
            "store_id": rec.get("store_id"),
            "lender_id": lender["id"],
            "advance_id": rec.get("advance_id"),
            "advance_line_id": rec.get("advance_line_id"),
            "payment_id": rec.get("payment_id"),
            "voucher_id": rec.get("voucher_id"),
            "share_id": (self.state.find("payments", "id", rec["payment_id"]) or {}).get("share_id"),
            "amount_cents": cents,
            "repaid_cents": 0,
            "waived_cents": 0,
            "status": "outstanding",
            "reason": "lender_recovered",
            "recovery_id": rec["id"],
            "created_at": now_iso(),
        }
        self.state.data["store_dues"].append(due)
        if line.get("due_id") is None:
            line["due_id"] = due["id"]
        return due

    # ---------------------------------------------------- store repayments
    def create_store_repayment(self, body: dict) -> dict:
        with self.state.lock:
            store_id = body.get("store_id")
            lender = self._lender(body.get("lender_id"))
            cents = parse_cents(body.get("amount_cents"), "amount_cents")
            biz_id = body.get("biz_id")
            advance_id = body.get("advance_id")
            fingerprint = canonical({"store_id": store_id, "lender_id": lender["id"],
                                      "amount_cents": cents, "advance_id": advance_id})
            replay = self._dedupe(
                "store_repayments", biz_id, fingerprint,
                lambda prior: {"repayment": prior, "lender": self.lender_summary(lender),
                               "replayed": True})
            if replay is not None:
                return replay
            dues = [d for d in self.state.data["store_dues"]
                    if d["lender_id"] == lender["id"] and d.get("store_id") == store_id]
            if advance_id:
                dues = [d for d in dues if d.get("advance_id") == advance_id]
            outstanding = sum(max(0, int(d["amount_cents"]) - int(d.get("repaid_cents", 0))
                                  - int(d.get("waived_cents", 0))) for d in dues)
            if outstanding <= 0:
                raise Unprocessable("NO_STORE_DUE",
                                    f"门店 {store_id} 没有欠垫款方 {lender['id']} 的待偿本金")
            if cents > outstanding:
                raise Unprocessable("STORE_REPAYMENT_EXCEEDS_DUE",
                                    f"门店 {store_id} 欠垫款方 {lender['id']} 本金 {outstanding} 分，"
                                    f"偿还 {cents} 分超出",
                                    {"due_cents": outstanding, "requested_cents": cents})
            keep = cents
            allocations: list[dict] = []
            for due in sorted(dues, key=lambda d: (d.get("created_at", ""), d["id"])):
                if keep <= 0:
                    break
                left = int(due["amount_cents"]) - int(due.get("repaid_cents", 0)) \
                    - int(due.get("waived_cents", 0))
                if left <= 0:
                    continue
                take = min(left, keep)
                due["repaid_cents"] = int(due.get("repaid_cents", 0)) + take
                due["status"] = ("repaid"
                                 if due["repaid_cents"] >= int(due["amount_cents"])
                                 - int(due.get("waived_cents", 0)) else "partially_repaid")
                try:
                    line = self._find_line(due["advance_line_id"])
                except NotFound:
                    line = None
                if line is not None:
                    line["store_repaid_cents"] = int(line.get("store_repaid_cents", 0)) + take
                allocations.append({
                    "due_id": due["id"],
                    "advance_id": due.get("advance_id"),
                    "advance_line_id": due.get("advance_line_id"),
                    "payment_id": due.get("payment_id"),
                    "amount_cents": take,
                })
                keep -= take
            repayment = {
                "id": self.state.next_id("SRP"),
                "store_id": store_id,
                "lender_id": lender["id"],
                "amount_cents": cents,
                "biz_id": biz_id,
                "canonical": fingerprint,
                "allocations": allocations,
                "note": body.get("note", "门店偿还欠垫款方本金"),
                "created_at": now_iso(),
            }
            self.state.data["store_repayments"].append(repayment)
            self._lender_ledger(lender, "STORE_REPAY_IN", cents, repayment["id"],
                                f"门店 {store_id} 偿还欠垫款方本金 {from_cents(cents)} 元")
            self._save()
            return {"repayment": repayment, "lender": self.lender_summary(lender),
                    "replayed": False}

    def list_store_dues(self) -> dict:
        return {"store_dues": self.state.data["store_dues"],
                "store_repayments": self.state.data["store_repayments"]}

    # ------------------------------------------------------------- report
    def advance_snapshot(self) -> dict:
        return {
            "lenders": [self.lender_summary(l) for l in self.state.data["lenders"]],
            "advances": self.state.data["advances"],
            "store_receipts": self.state.data["advance_receipts"],
            "store_dues": self.state.data["store_dues"],
            "store_repayments": self.state.data["store_repayments"],
            "payment_receipts": self.state.data["payment_receipts"],
        }
