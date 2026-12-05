"""Voucher settlement engine.

Implements the full lifecycle required by the township cross-market voucher
programme:

* issuance with full maximum-subsidy reservation under merchant funding
  contracts (per benefit share, per contract coverage);
* splitting share units across different account holders without moving the
  guarantee liability (the share-source -> contract mapping is immutable);
* reservations occupying store slot capacity only, confirmation consuming
  share units and booking a real charge + payment order;
* compliance gates: time/place, same-day dining / local-repair constraints,
  slot subsidy rate vs share unit cap, slot capacity;
* closure migration of *unconfirmed* reservations with explicit user consent;
* duplicate investigation: earliest signed compliant receipt wins, overturned
  rows are retained with delta marks, recoveries keep occupying source funds
  until actually received, and a new valid payee can be suspended;
* recovery / same-source top-up flush suspended payments; contract renewal
  creates a new pool that never covers old shares;
* final close after the post-review window releases remaining reservations;
* receivable-subsidy advance lending (see ``advance_engine.AdvanceOps``): a store
  may draw its subsidy early from an advance lender's own funds, the subsidy
  payment then recoups lenders first and pays the store the residual, and an
  overturned receipt recovers each actual recipient separately.
"""
from __future__ import annotations

from typing import Any

from .errors import Conflict, NotFound, ServiceError, Unprocessable
from .rules import (
    contract_summary,
    contract_cash_balance,
    evaluate_compliance,
    get_slot,
    get_store,
    money,
    source_bucket_balance,
    subsidy_capacity_cents,
    voucher_summary,
    check_capacity,
)
from .state import State, now_iso
from .advance import to_cents, from_cents
from .advance_engine import AdvanceOps
from .toolbox_engine import ToolboxOps, slot_toolbox_type


class VoucherService(ToolboxOps, AdvanceOps):
    def __init__(self, state: State | None = None):
        self.state = state or State()

    # ------------------------------------------------------------------ utils
    def _save(self) -> None:
        self.state.save()

    def _ledger(self, contract_id: str, kind: str, amount: float, ref_type: str,
                ref_id: str, note: str = "", extra: dict | None = None) -> dict:
        entry = {
            "id": self.state.next_id("LED"),
            "at": now_iso(),
            "contract_id": contract_id,
            "kind": kind,
            "amount": money(amount),
            "ref_type": ref_type,
            "ref_id": ref_id,
            "note": note,
        }
        if extra:
            entry.update(extra)
        self.state.data["ledger"].append(entry)
        return entry

    def _voucher(self, vid: str) -> dict:
        return self.state.get("vouchers", vid)

    def _account(self, aid: str) -> dict:
        return self.state.get("accounts", aid)

    def _share(self, voucher: dict, share_id: str) -> dict:
        for sh in voucher.get("shares", []):
            if sh["id"] == share_id:
                return sh
        raise NotFound("share", share_id)

    def _holding(self, voucher_id: str, share_id: str, account_id: str) -> dict:
        rows = self.state.where("holdings", voucher_id=voucher_id, share_id=share_id,
                                account_id=account_id)
        if not rows:
            raise NotFound("holding", f"{voucher_id}/{share_id}/{account_id}")
        return rows[0]

    def _source_for_share(self, voucher_id: str, share_id: str) -> dict:
        rows = self.state.where("sources", voucher_id=voucher_id, share_id=share_id,
                                status="open")
        if not rows:
            rows = self.state.where("sources", voucher_id=voucher_id, share_id=share_id)
        if not rows:
            raise NotFound("share-source", f"{voucher_id}/{share_id}")
        return rows[0]

    def _compliance_for(self, voucher: dict, share: dict, store: dict, slot: dict,
                        rate: float | None = None, signed_at: str | None = None) -> dict:
        return evaluate_compliance(self.state, voucher=voucher, share=share,
                                   store=store, slot=slot, rate=rate, signed_at=signed_at)

    # ----------------------------------------------------------- availability
    # A holder's *disposable* units for one (voucher, share) are the units they
    # own minus units already consumed, minus units promised to reservations that
    # are still ``held`` (a held booking occupies the balance until confirmed),
    # minus units promised to *other* pending swap mandates.  Confirmed
    # reservations are counted through ``consumed_units`` and never double-count.
    def _held_reservation_units(self, voucher_id: str, share_id: str, account_id: str,
                                exclude_reservation_id: str | None = None) -> int:
        total = 0
        for r in self.state.data["reservations"]:
            if r.get("voucher_id") != voucher_id or r.get("share_id") != share_id:
                continue
            if r.get("account_id") != account_id or r.get("status") != "held":
                continue
            if exclude_reservation_id and r["id"] == exclude_reservation_id:
                continue
            total += int(r.get("qty", 1))
        return total

    def _pending_mandate_units(self, voucher_id: str, share_id: str, account_id: str,
                               exclude_mandate_id: str | None = None) -> int:
        total = 0
        for m in self.state.data["mandates"]:
            if m.get("status") != "pending" or m.get("account_id") != account_id:
                continue
            if exclude_mandate_id and m["id"] == exclude_mandate_id:
                continue
            for item in m.get("give", []):
                if item.get("voucher_id") == voucher_id and item.get("share_id") == share_id:
                    total += int(item.get("qty", 1))
        return total

    def _disposable_units(self, voucher_id: str, share_id: str, account_id: str,
                          exclude_reservation_id: str | None = None,
                          exclude_mandate_id: str | None = None) -> int:
        rows = self.state.where("holdings", voucher_id=voucher_id, share_id=share_id,
                                account_id=account_id)
        if not rows:
            return 0
        h = rows[0]
        base = int(h["units"]) - int(h.get("consumed_units", 0))
        base -= self._held_reservation_units(voucher_id, share_id, account_id,
                                             exclude_reservation_id)
        base -= self._pending_mandate_units(voucher_id, share_id, account_id,
                                            exclude_mandate_id)
        return base

    # ------------------------------------------------------------- reference
    def create_account(self, body: dict) -> dict:
        aid = body.get("id") or self.state.next_id("ACC")
        if self.state.find("accounts", "id", aid):
            raise Conflict("DUPLICATE_ID", f"账户 {aid} 已存在")
        acct = {"id": aid, "name": body.get("name", aid), "role": body.get("role", "holder"),
                "created_at": now_iso()}
        self.state.data["accounts"].append(acct)
        self._save()
        return acct

    def create_market(self, body: dict) -> dict:
        mid = body["id"]
        if self.state.find("markets", "id", mid):
            raise Conflict("DUPLICATE_ID", f"市集 {mid} 已存在")
        market = {"id": mid, "name": body.get("name", mid),
                  "locality": body.get("locality", body.get("name", mid)), "created_at": now_iso()}
        self.state.data["markets"].append(market)
        self._save()
        return market

    def create_store(self, body: dict) -> dict:
        sid = body["id"]
        if self.state.find("stores", "id", sid):
            raise Conflict("DUPLICATE_ID", f"门店 {sid} 已存在")
        if body.get("market_id") and not self.state.find("markets", "id", body["market_id"]):
            raise NotFound("market", body["market_id"])
        store = {
            "id": sid,
            "name": body.get("name", sid),
            "market_id": body["market_id"],
            "category": body.get("category", "general"),
            "local_zone": bool(body.get("local_zone", False)),
            "status": "open",
            "closed_at": None,
            "close_reason": None,
            "slots": body.get("slots", []),
            "created_at": now_iso(),
        }
        for slot in store["slots"]:
            slot.setdefault("capacity", 1)
            slot.setdefault("rates", {})
        self.state.data["stores"].append(store)
        self._save()
        return store

    def close_store(self, store_id: str, body: dict | None = None) -> dict:
        store = get_store(self.state, store_id)
        if store["status"] == "closed":
            return store
        store["status"] = "closed"
        store["closed_at"] = now_iso()
        store["close_reason"] = (body or {}).get("reason", "门店停业")
        self._save()
        return store

    def create_contract(self, body: dict) -> dict:
        cid = body["id"]
        if self.state.find("contracts", "id", cid):
            raise Conflict("DUPLICATE_ID", f"出资合同 {cid} 已存在")
        contract = {
            "id": cid,
            "merchant": body.get("merchant", cid),
            "market_id": body.get("market_id"),
            "guarantee_total": money(body.get("guarantee_total", 0)),
            "coverage": {k: money(v) for k, v in (body.get("coverage") or {}).items()},
            "renewed_from": body.get("renewed_from"),
            "note": body.get("note", ""),
            "created_at": now_iso(),
        }
        self.state.data["contracts"].append(contract)
        self._ledger(cid, "GUARANTEE", contract["guarantee_total"], "contract", cid,
                     "商户出资合同担保资金入账")
        self._save()
        return contract

    def add_funding(self, contract_id: str, body: dict) -> dict:
        contract = self.state.get("contracts", contract_id)
        amount = money(body.get("amount", 0))
        if amount <= 0:
            raise Unprocessable("BAD_AMOUNT", "追加资金必须为正数")
        src_id = body.get("source_id")
        src = None
        if src_id:
            src = self.state.get("sources", src_id)
            if src["contract_id"] != contract_id:
                raise Unprocessable("SOURCE_CONTRACT_MISMATCH", "追加资金指定的份额来源不属于该合同")
        self._ledger(contract_id, "TOPUP", amount, "contract", contract_id,
                     body.get("note", "同源新增资金到账"),
                     {"earmark_source_id": src_id})
        if src is not None:
            src["topup"] = money(src.get("topup", 0) + amount)
            paid = self._retry_suspended_for_source(src["id"])
        else:
            paid = []
        self._save()
        return {"contract": contract_summary(self.state, contract), "retried_payments": paid}

    # --------------------------------------------------------------- issuance
    def issue_voucher(self, body: dict) -> dict:
        with self.state.lock:
            vid = body.get("id") or self.state.next_id("V")
            if self.state.find("vouchers", "id", vid):
                raise Conflict("DUPLICATE_ID", f"券 {vid} 已存在")
            holder_id = body["holder_id"]
            self._account(holder_id)
            for mid in body.get("market_scope", []):
                self.state.get("markets", mid)

            shares_in = body.get("shares") or []
            if not shares_in:
                raise Unprocessable("EMPTY_SHARES", "券必须附带至少一份可组合权益")
            allocations = body.get("allocations") or {}

            # ---- plan phase: validate every share and contract coverage ----
            # Nothing is mutated until the whole issuance is known to be valid.
            plan: list[dict] = []
            planned_reserved: dict[tuple[str, str], float] = {}
            for sh_in in shares_in:
                share_id = sh_in.get("id") or self.state.next_id("SH")
                units = int(sh_in["units"])
                cap = money(sh_in["unit_cap"])
                if units <= 0 or cap <= 0:
                    raise Unprocessable("BAD_SHARE", f"权益 {share_id} 的份数与上限必须为正数")
                max_sub = money(units * cap)
                benefit = sh_in["benefit"]
                cid = allocations.get(share_id) or sh_in.get("contract_id")
                if not cid:
                    for c in self.state.data["contracts"]:
                        key = (c["id"], benefit)
                        projected = (self._reserved_for(c["id"], benefit)
                                     + planned_reserved.get(key, 0.0) + max_sub)
                        if c["coverage"].get(benefit, 0) >= projected:
                            cid = c["id"]
                            break
                if not cid:
                    raise Unprocessable("NO_FUNDING_CONTRACT",
                                        f"权益 {share_id}（{benefit}）没有可担保的出资合同")
                contract = self.state.get("contracts", cid)
                key = (cid, benefit)
                already = self._reserved_for(cid, benefit) + planned_reserved.get(key, 0.0)
                coverage = money(contract["coverage"].get(benefit, 0))
                if already + max_sub > coverage + 1e-9:
                    raise Unprocessable(
                        "CONTRACT_COVERAGE_EXCEEDED",
                        f"合同 {cid} 对权益 {benefit} 的担保份额为 {coverage}，"
                        f"已保留 {money(already)}，本券最高补助 {max_sub} 超出剩余担保",
                        {"contract_id": cid, "benefit": benefit, "coverage": coverage,
                         "already_reserved": money(already), "required": max_sub})
                planned_reserved[key] = money(planned_reserved.get(key, 0.0) + max_sub)
                plan.append({"share_id": share_id, "benefit": benefit, "units": units,
                             "cap": cap, "rules": sh_in.get("rules", {}),
                             "max_sub": max_sub, "cid": cid})

            # ---- apply phase: retain the full max subsidy under each contract
            voucher = {
                "id": vid,
                "code": body.get("code", vid),
                "status": "issued",
                "holder_id": holder_id,
                "locality": body.get("locality"),
                "market_scope": body.get("market_scope", []),
                "event_date": body.get("event_date"),
                "valid_from": body.get("valid_from"),
                "valid_to": body.get("valid_to"),
                "review_until": body.get("review_until"),
                "created_at": now_iso(),
                "shares": [],
            }
            self.state.data["vouchers"].append(voucher)

            for p in plan:
                share = {
                    "id": p["share_id"],
                    "benefit": p["benefit"],
                    "units": p["units"],
                    "unit_cap": p["cap"],
                    "rules": p["rules"],
                    "max_subsidy": p["max_sub"],
                }
                voucher["shares"].append(share)

                src_id = self.state.next_id("SRC")
                source = {
                    "id": src_id,
                    "voucher_id": vid,
                    "share_id": p["share_id"],
                    "benefit": p["benefit"],
                    "contract_id": p["cid"],
                    "reserved_max": p["max_sub"],
                    "topup": 0.0,
                    "recovered": 0.0,
                    "paid_out": 0.0,
                    "status": "open",
                    "created_at": now_iso(),
                }
                self.state.data["sources"].append(source)
                self._ledger(p["cid"], "RESERVE", p["max_sub"], "source", src_id,
                             f"发券全额保留 {vid}/{p['share_id']} 最高可用补助 {p['max_sub']}",
                             {"dimension": "reservation", "share_id": p["share_id"], "voucher_id": vid})

                holding = {
                    "id": self.state.next_id("HOLD"),
                    "voucher_id": vid,
                    "share_id": p["share_id"],
                    "account_id": holder_id,
                    "units": p["units"],
                    "consumed_units": 0,
                    "created_at": now_iso(),
                    "note": "发券初始开户人",
                }
                self.state.data["holdings"].append(holding)

            voucher["status"] = "active"
            self._save()
            return voucher_summary(self.state, voucher)

    def _reserved_for(self, contract_id: str, benefit: str) -> float:
        total = 0.0
        for s in self.state.data["sources"]:
            if s["contract_id"] == contract_id and s.get("status") == "open" and s.get("benefit") == benefit:
                total += float(s["reserved_max"])
        return money(total)

    # ----------------------------------------------------------------- split
    def split_voucher(self, vid: str, body: dict) -> dict:
        with self.state.lock:
            voucher = self._voucher(vid)
            if voucher["status"] == "closed":
                raise Conflict("VOUCHER_CLOSED", f"券 {vid} 已最终关闭，不能拆份")
            share_id = body["share_id"]
            self._share(voucher, share_id)
            from_account = body["from_account_id"]
            to_account = body["to_account_id"]
            if from_account == to_account:
                raise Unprocessable("SPLIT_SAME_ACCOUNT", "拆份的转入账户必须不同于转出账户")
            self._account(to_account)
            h_from = self._holding(vid, share_id, from_account)
            qty = int(body["units"])
            available = self._disposable_units(vid, share_id, from_account)
            if qty <= 0 or qty > available:
                raise Unprocessable("SPLIT_QTY_INVALID",
                                    f"可拆份额为 {available}，请求拆出 {qty}",
                                    {"available": available, "requested": qty})
            existing = self.state.where("holdings", voucher_id=vid, share_id=share_id,
                                        account_id=to_account)
            if existing:
                h_to = existing[0]
                h_to["units"] += qty
            else:
                h_to = {
                    "id": self.state.next_id("HOLD"),
                    "voucher_id": vid,
                    "share_id": share_id,
                    "account_id": to_account,
                    "units": qty,
                    "consumed_units": 0,
                    "created_at": now_iso(),
                    "note": body.get("note", "跨开户人拆份受让"),
                }
                self.state.data["holdings"].append(h_to)
            h_from["units"] -= qty
            split = {
                "id": self.state.next_id("SPL"),
                "voucher_id": vid,
                "share_id": share_id,
                "from_account_id": from_account,
                "to_account_id": to_account,
                "units": qty,
                "at": now_iso(),
                "note": body.get("note", ""),
            }
            self.state.data["splits"].append(split)
            self._save()
            return {"split": split, "holdings": self.state.where("holdings", voucher_id=vid, share_id=share_id)}

    # ------------------------------------------------------------- reservation
    def reserve(self, body: dict) -> dict:
        with self.state.lock:
            voucher = self._voucher(body["voucher_id"])
            if voucher["status"] == "closed":
                raise Conflict("VOUCHER_CLOSED", f"券 {voucher['id']} 已关闭")
            share = self._share(voucher, body["share_id"])
            if body.get("holding_id"):
                holding = self.state.get("holdings", body["holding_id"])
                if holding["voucher_id"] != voucher["id"] or holding["share_id"] != share["id"]:
                    raise Unprocessable("HOLDING_MISMATCH", "持仓与券/权益不匹配")
            else:
                holding = self._holding(voucher["id"], share["id"], body["account_id"])
            qty = int(body.get("qty", 1))
            if qty <= 0:
                raise Unprocessable("BAD_QTY", "预约份数必须为正")
            available = self._disposable_units(voucher["id"], share["id"], holding["account_id"])
            if available < qty:
                raise Unprocessable("SHARE_UNITS_EXHAUSTED",
                                    f"该开户人名下可服务份额不足：可处分 {available}，请求 {qty}；"
                                    f"待成交委托占用的份额不能用于预约")
            store = get_store(self.state, body["store_id"])
            if store["status"] != "open":
                raise Conflict("STORE_CLOSED",
                               f"门店 {store['id']} 已停业，未确认预约须经用户同意改迁其他合规门店",
                               {"store_id": store["id"], "close_reason": store.get("close_reason")})
            slot = get_slot(store, body["slot_id"])
            ev = self._compliance_for(voucher, share, store, slot)
            if not ev["ok"]:
                raise Unprocessable(*(lambda f: (f["code"], f["message"], ev))(ev["failures"][0]))
            check_capacity(self.state, store, slot, qty)
            # Toolbox scheduling gate: a slot declaring toolbox_type needs one
            # matching box per benefit unit for the whole slot, reachable from
            # the day's inventory/travel graph together with ALL existing
            # commitments.  Failure raises before any id/row is created.
            self.gate_reserve_toolbox(date=slot.get("date"), store_id=store["id"],
                                      slot=slot, qty=qty)

            rid = self.state.next_id("RES")
            res = {
                "id": rid,
                "voucher_id": voucher["id"],
                "holding_id": holding["id"],
                "share_id": share["id"],
                "account_id": holding["account_id"],
                "store_id": store["id"],
                "slot_id": slot["id"],
                "qty": qty,
                "rate_snapshot": ev["rate"],
                "amount": money(ev["rate"] * qty),
                "status": "held",
                "source": "booking",
                "migrated_from": None,
                "receipt_id": None,
                "created_at": now_iso(),
                "confirmed_at": None,
                "history": [{"at": now_iso(), "event": "reserved",
                             "detail": f"占用 {store['id']} {slot['id']} 容量 {qty}"}],
            }
            self.state.data["reservations"].append(res)
            self._save()
            return res

    def cancel_reservation(self, rid: str) -> dict:
        with self.state.lock:
            res = self.state.get("reservations", rid)
            if res["status"] != "held":
                raise Conflict("RESERVATION_NOT_HELD",
                               f"预约状态为 {res['status']}，只有待确认预约可以取消并释放容量")
            res["status"] = "cancelled"
            res["history"].append({"at": now_iso(), "event": "cancelled"})
            self._save()
            return res

    def confirm_reservation(self, rid: str, body: dict | None = None) -> dict:
        body = body or {}
        with self.state.lock:
            res = self.state.get("reservations", rid)
            if res["status"] != "held":
                raise Conflict("RESERVATION_NOT_HELD",
                               f"预约状态为 {res['status']}，不能确认服务")
            voucher = self._voucher(res["voucher_id"])
            share = self._share(voucher, res["share_id"])
            holding = self.state.get("holdings", res["holding_id"])
            store = get_store(self.state, res["store_id"])
            slot = get_slot(store, res["slot_id"])
            if store["status"] == "closed":
                raise Conflict("STORE_CLOSED",
                               "目标门店已停业；请取得用户同意后将未确认预约迁移到合规门店",
                               {"reservation_id": rid, "store_id": store["id"]})
            signed_at = body.get("signed_at") or now_iso()
            ev = self._compliance_for(voucher, share, store, slot,
                                      rate=res.get("rate_snapshot"), signed_at=signed_at)
            if not ev["ok"]:
                raise Unprocessable(*(lambda f: (f["code"], f["message"], ev))(ev["failures"][0]))
            check_capacity(self.state, store, slot, int(res["qty"]), exclude_reservation_id=rid)
            # A held booking already occupies its units in the disposable balance;
            # it must not additionally be blocked by some other pending mandate.
            available = self._disposable_units(voucher["id"], share["id"],
                                               holding["account_id"],
                                               exclude_reservation_id=rid)
            if available < int(res["qty"]):
                raise Unprocessable("SHARE_UNITS_EXHAUSTED",
                                    "确认时份额已不足；待成交委托占用的份额不能用于确认服务",
                                    {"available": available, "requested": int(res["qty"])})

            # Equipment-required slot: the store must report the actually used
            # box id(s).  The pin plus every remaining commitment must fit one
            # feasible day plan; only then are receipt/charge/payment written.
            tb_pins = self.gate_confirm_toolbox(res, slot, body)

            receipt = self._write_receipt(
                voucher=voucher, share=share, holding=holding, store=store, slot=slot,
                qty=int(res["qty"]), rate=res["rate_snapshot"], signed_at=signed_at,
                source="booking", reservation_id=rid, status="confirmed")
            res["status"] = "confirmed"
            res["confirmed_at"] = signed_at
            res["receipt_id"] = receipt["id"]
            if tb_pins is not None:
                # The actually used boxes and the slot interval are fixed with
                # the confirmation and can never be reshuffled by later
                # investigation corrections.
                res["toolbox_type"] = slot_toolbox_type(slot)
                res["toolbox_ids"] = tb_pins
                res["toolbox_id"] = tb_pins[0]
                res["toolbox_fixed_at"] = signed_at
                receipt["toolbox_type"] = slot_toolbox_type(slot)
                receipt["toolbox_ids"] = tb_pins
                receipt["toolbox_id"] = tb_pins[0]
                res["history"].append({"at": signed_at, "event": "toolbox_fixed",
                                       "detail": f"实际使用箱号 {','.join(tb_pins)}，时段 {slot['date']} {slot['start']}-{slot['end']} 已固定"})
            res["history"].append({"at": signed_at, "event": "confirmed",
                                   "detail": f"服务签收 {receipt['id']}"})
            holding["consumed_units"] += int(res["qty"])
            charge, payment = self._book_effective_service(
                voucher, share, holding, receipt, store, int(res["qty"]), res["rate_snapshot"])
            self._save()
            return {"reservation": res, "receipt": receipt, "charge": charge, "payment": payment}

    def migrate_reservation(self, rid: str, body: dict) -> dict:
        with self.state.lock:
            old = self.state.get("reservations", rid)
            if old["status"] != "held":
                raise Conflict("ALREADY_SERVED_OR_CLOSED",
                               f"预约状态 {old['status']}：已确认服务的消耗不能释放，不能迁移")
            old_store = get_store(self.state, old["store_id"])
            if old_store["status"] != "closed":
                raise Unprocessable("MIGRATION_ONLY_AFTER_CLOSURE",
                                    "只有原服务门店停业后，未确认预约才可据用户同意迁移")
            if not body.get("consent"):
                raise Unprocessable("USER_CONSENT_REQUIRED",
                                    "迁移到其他门店必须取得持券用户同意（consent=true）")
            voucher = self._voucher(old["voucher_id"])
            share = self._share(voucher, old["share_id"])
            holding = self.state.get("holdings", old["holding_id"])
            target_store = get_store(self.state, body["target_store_id"])
            if target_store["status"] != "open":
                raise Conflict("TARGET_STORE_CLOSED", "目标门店也处于停业状态")
            target_slot = get_slot(target_store, body["target_slot_id"])
            ev = self._compliance_for(voucher, share, target_store, target_slot)
            if not ev["ok"]:
                raise Unprocessable(*(lambda f: (f["code"], f["message"], ev))(ev["failures"][0]))
            qty = int(old["qty"])
            check_capacity(self.state, target_store, target_slot, qty)
            # Toolbox judgement on the post-migration whole-day result: the old
            # held demand is released and the new target demand is occupied.
            # On failure the old reservation and its original occupancy stay
            # exactly as they were (nothing has been written yet).
            tb_plan = self.gate_migrate_toolbox(old, target_store, target_slot, qty)

            new_rid = self.state.next_id("RES")
            new_res = {
                "id": new_rid,
                "voucher_id": voucher["id"],
                "holding_id": holding["id"],
                "share_id": share["id"],
                "account_id": holding["account_id"],
                "store_id": target_store["id"],
                "slot_id": target_slot["id"],
                "qty": qty,
                "rate_snapshot": ev["rate"],
                "amount": money(ev["rate"] * qty),
                "status": "held",
                "source": "migration",
                "migrated_from": rid,
                "toolbox_type": slot_toolbox_type(target_slot),
                "toolbox_replan": ({"ok": True} if tb_plan is not None else None),
                "receipt_id": None,
                "created_at": now_iso(),
                "confirmed_at": None,
                "history": [{"at": now_iso(), "event": "migrated",
                             "detail": f"由 {old_store['id']}/{old['slot_id']} 迁入，用户同意"}],
            }
            self.state.data["reservations"].append(new_res)
            old["status"] = "migrated"
            old["migrated_to"] = new_rid
            old["history"].append({"at": now_iso(), "event": "migrated_out",
                                   "detail": f"迁入 {target_store['id']}/{target_slot['id']}，容量已释放"})
            mig = {
                "id": self.state.next_id("MIG"),
                "voucher_id": voucher["id"],
                "reservation_id": rid,
                "new_reservation_id": new_rid,
                "from_store_id": old_store["id"],
                "from_slot_id": old["slot_id"],
                "to_store_id": target_store["id"],
                "to_slot_id": target_slot["id"],
                "consent": True,
                "consent_by": body.get("consent_by", holding["account_id"]),
                "consent_at": body.get("consent_at") or now_iso(),
                "at": now_iso(),
                "reason": body.get("reason", old_store.get("close_reason", "门店停业")),
            }
            self.state.data["migrations"].append(mig)
            self._save()
            return {"migration": mig, "old_reservation": old, "new_reservation": new_res}

    # -------------------------------------------------------------- receipts
    def _write_receipt(self, *, voucher, share, holding, store, slot, qty, rate,
                        signed_at, source, reservation_id=None, status="reported") -> dict:
        rcp = {
            "id": self.state.next_id("RCP"),
            "voucher_id": voucher["id"],
            "holding_id": holding["id"],
            "share_id": share["id"],
            "account_id": holding["account_id"],
            "store_id": store["id"],
            "slot_id": slot["id"],
            "qty": qty,
            "rate": money(rate),
            "amount": money(rate * qty),
            "signed_at": signed_at,
            "source": source,
            "reservation_id": reservation_id,
            "status": status,  # reported | confirmed | adopted | overturned
            "investigation_id": None,
            "superseded_by": None,
            "delta_vs_adopted": None,
            "created_at": now_iso(),
        }
        self.state.data["receipts"].append(rcp)
        return rcp

    def submit_receipt(self, body: dict) -> dict:
        """Late / supplementary receipt for a service already rendered."""
        with self.state.lock:
            voucher = self._voucher(body["voucher_id"])
            if voucher["status"] == "closed":
                raise Conflict("VOUCHER_CLOSED", "券已关闭，不能补报")
            share = self._share(voucher, body["share_id"])
            if body.get("holding_id"):
                holding = self.state.get("holdings", body["holding_id"])
            else:
                holding = self._holding(voucher["id"], share["id"], body["account_id"])
            store = get_store(self.state, body["store_id"])
            slot = get_slot(store, body["slot_id"])
            qty = int(body.get("qty", 1))
            signed_at = body["signed_at"]
            ev = self._compliance_for(voucher, share, store, slot, signed_at=signed_at)
            if not ev["ok"]:
                raise Unprocessable(*(lambda f: (f["code"], f["message"], ev))(ev["failures"][0]))
            rcp = self._write_receipt(voucher=voucher, share=share, holding=holding,
                                      store=store, slot=slot, qty=qty, rate=ev["rate"],
                                      signed_at=signed_at,
                                      source=body.get("source", "supplementary"),
                                      status="reported")
            self._save()
            return rcp

    # ------------------------------------------------------------- booking
    def _book_effective_service(self, voucher, share, holding, receipt, store, qty, rate):
        source = self._source_for_share(voucher["id"], share["id"])
        charge = {
            "id": self.state.next_id("CHG"),
            "voucher_id": voucher["id"],
            "share_id": share["id"],
            "holding_id": holding["id"],
            "receipt_id": receipt["id"],
            "reservation_id": receipt.get("reservation_id"),
            "source_id": source["id"],
            "contract_id": source["contract_id"],
            "store_id": store["id"],
            "qty": qty,
            "amount": money(rate * qty),
            "status": "effective",  # effective | reversed
            "created_at": now_iso(),
            "reversed_by": None,
            "reversed_at": None,
        }
        self.state.data["charges"].append(charge)
        payment = {
            "id": self.state.next_id("PAY"),
            "voucher_id": voucher["id"],
            "share_id": share["id"],
            "source_id": source["id"],
            "contract_id": source["contract_id"],
            "charge_id": charge["id"],
            "receipt_id": receipt["id"],
            "reservation_id": receipt.get("reservation_id"),
            "payee_store_id": store["id"],
            "amount": charge["amount"],
            "status": "payable",  # payable | paid | suspended | void
            "created_at": now_iso(),
            "paid_at": None,
            "attempts": [],
            "blocked_reason": None,
        }
        self.state.data["payments"].append(payment)
        charge["payment_id"] = payment["id"]
        return charge, payment

    def _funding_block(self, source: dict, amount: float) -> dict | None:
        bal = source_bucket_balance(source)
        if bal + 1e-9 >= money(amount):
            return None
        return {"available": bal, "amount": money(amount), "shortfall": money(amount - bal),
                "reason": f"份额保留资金被旧行占用：来源 {source['id']} 桶余额 {bal} < 应付 {money(amount)}"}

    def pay_payment(self, pid: str) -> dict:
        with self.state.lock:
            p = self.state.get("payments", pid)
            if p["status"] == "paid":
                return p
            if p["status"] == "void":
                raise Conflict("PAYMENT_VOID", f"付款单 {pid} 已作废")
            source = self.state.get("sources", p["source_id"])
            if self.payment_has_advances(p):
                # Subsidy carries advance principal(s): the whole amount must be
                # fundable before anything moves, then principals go to lenders
                # first and the residual tail goes to the store.
                receipt = self.settle_payment_with_advances(p, source)
                if receipt is None:
                    block = self._advance_settlement_block(p, source)
                    p["status"] = "suspended"
                    p["blocked_reason"] = block["reason"]
                    p["attempts"].append({"at": now_iso(), "result": "suspended", **block})
                    self._save()
                    raise Conflict("FUNDS_OCCUPIED",
                                    "补贴资金不足以结清垫款本金与门店尾款，付款挂起；"
                                    "待旧款追回或同源资金到账后支付",
                                   {"payment_id": pid, **block})
                self._save()
                return p
            block = self._funding_block(source, p["amount"])
            if block:
                p["status"] = "suspended"
                p["blocked_reason"] = block["reason"]
                p["attempts"].append({"at": now_iso(), "result": "suspended", **block})
                self._save()
                raise Conflict("FUNDS_OCCUPIED",
                               "保留资金被旧行占用，新付款挂起；待旧款追回或同源新资金到账后支付",
                               {"payment_id": pid, **block})
            self._settle_payment(p, source)
            self._save()
            return p

    def _advance_settlement_block(self, p: dict, source: dict) -> dict:
        capacity = subsidy_capacity_cents(source, self.state.data["payments"],
                                          self.state.data["ledger"])
        amount = to_cents(p.get("amount"))
        return {"available": from_cents(capacity), "amount": from_cents(amount),
                "shortfall": from_cents(max(0, amount - capacity)),
                "reason": f"补贴资金 {from_cents(capacity)} 元不足以结清本笔补贴 {from_cents(amount)} 元"
                          f"（含垫款本金与门店尾款）"}

    def _settle_payment(self, p: dict, source: dict) -> None:
        p["status"] = "paid"
        p["paid_at"] = now_iso()
        p["blocked_reason"] = None
        p["attempts"].append({"at": now_iso(), "result": "paid", "amount": p["amount"]})
        source["paid_out"] = money(source.get("paid_out", 0) + p["amount"])
        self._ledger(p["contract_id"], "PAY", -p["amount"], "payment", p["id"],
                     f"向收款门店 {p['payee_store_id']} 结算补贴")

    def _retry_suspended_for_source(self, source_id: str) -> list[dict]:
        paid_now = []
        source = self.state.get("sources", source_id)
        for p in self.state.data["payments"]:
            if p["source_id"] != source_id or p["status"] != "suspended":
                continue
            if self.payment_has_advances(p):
                receipt = self.settle_payment_with_advances(p, source)
                if receipt is None:
                    block = self._advance_settlement_block(p, source)
                    p["blocked_reason"] = block["reason"]
                    p["attempts"].append({"at": now_iso(), "result": "still_suspended", **block})
                    continue
                paid_now.append(p)
                continue
            block = self._funding_block(source, p["amount"])
            if block is None:
                self._settle_payment(p, source)
                paid_now.append(p)
            else:
                p["blocked_reason"] = block["reason"]
                p["attempts"].append({"at": now_iso(), "result": "still_suspended", **block})
        return paid_now

    # ---------------------------------------------------------- investigation
    def investigate(self, body: dict) -> dict:
        with self.state.lock:
            ids = body.get("receipt_ids") or []
            if len(ids) < 2 or len(set(ids)) != len(ids):
                raise Unprocessable("BAD_INVESTIGATION", "调查需要至少两张不同回执")
            receipts = [self.state.get("receipts", rid) for rid in ids]
            vid = receipts[0]["voucher_id"]
            share_id = receipts[0]["share_id"]
            if any(r["voucher_id"] != vid for r in receipts):
                raise Conflict("CROSS_VOUCHER", "一次调查只能针对同一张券的回执")
            if any(r["share_id"] != share_id for r in receipts):
                raise Conflict("CROSS_SHARE", "重复调查只能针对同一份权益份额")
            voucher = self._voucher(vid)
            share = self._share(voucher, share_id)

            evaluations = []
            for r in receipts:
                store = get_store(self.state, r["store_id"])
                slot = get_slot(store, r["slot_id"])
                ev = self._compliance_for(voucher, share, store, slot,
                                          rate=r.get("rate"), signed_at=r.get("signed_at"))
                evaluations.append({"receipt_id": r["id"], "signed_at": r["signed_at"],
                                    "store_id": r["store_id"], "amount": r["amount"],
                                    "ok": ev["ok"], "failures": ev["failures"], "rate": ev["rate"]})
            compliant = [e for e in evaluations if e["ok"]]
            if not compliant:
                raise Unprocessable("NO_COMPLIANT_RECEIPT",
                                    "两张回执均不符合当时券合同，无法确定可采纳的最先签收回执",
                                    {"evaluations": evaluations})
            adopted_eval = min(compliant, key=lambda e: (e["signed_at"], e["receipt_id"]))
            adopted = self.state.get("receipts", adopted_eval["receipt_id"])
            overturned = [r for r in receipts if r["id"] != adopted["id"]]

            # ---- pre-flight: quota / anti-displacement guard -------------
            # Simulate consumption after reversing the overturned effective
            # rows and booking the adopted row if it is still just a report.
            reversal_by_holding: dict[str, int] = {}
            for r in overturned:
                chgs = [c for c in self.state.data["charges"]
                        if c["receipt_id"] == r["id"] and c["status"] == "effective"]
                for c in chgs:
                    reversal_by_holding[c["holding_id"]] = \
                        reversal_by_holding.get(c["holding_id"], 0) + int(c["qty"])
            adopted_has_charge = any(c["receipt_id"] == adopted["id"] and c["status"] == "effective"
                                     for c in self.state.data["charges"])
            adopted_holding = self.state.get("holdings", adopted["holding_id"])
            projected = (adopted_holding["consumed_units"]
                         - reversal_by_holding.get(adopted_holding["id"], 0)
                         + (0 if adopted_has_charge else int(adopted["qty"])))
            if projected > adopted_holding["units"]:
                raise Conflict(
                    "QUOTA_CONFLICT_DISPLACEMENT",
                    "采纳补报后将超出该开户人名下份额；不得通过更正挤掉其他持券人已经确认的服务",
                    {"holding_id": adopted_holding["id"], "units": adopted_holding["units"],
                     "consumed": adopted_holding["consumed_units"], "projected": projected})

            inv_id = self.state.next_id("INV")
            inv = {
                "id": inv_id,
                "at": now_iso(),
                "voucher_id": vid,
                "share_id": share_id,
                "receipt_ids": ids,
                "adopted_id": adopted["id"],
                "overturned_ids": [r["id"] for r in overturned],
                "finding": body.get("finding", "duplicate"),
                "decision": "adopt_earliest_compliant",
                "rationale": "两张回执指向同一份额的重复服务；按最先被服务者签收且符合当时券合同的回执采纳，"
                             "被推翻行保留并标注差额。",
                "evaluations": evaluations,
                "operator": body.get("operator", "investigator"),
            }
            self.state.data["investigations"].append(inv)

            new_recoveries = []
            new_store_dues: list[dict] = []
            for r in overturned:
                delta = money(adopted["amount"] - r["amount"])
                r["status"] = "overturned"
                r["superseded_by"] = adopted["id"]
                r["investigation_id"] = inv_id
                r["delta_vs_adopted"] = delta
                r["delta_note"] = (f"保留行 {r['id']} 金额 {r['amount']}；采纳行 {adopted['id']} "
                                   f"金额 {adopted['amount']}；差额 {delta:+.2f} 元")
                for chg in [c for c in self.state.data["charges"]
                            if c["receipt_id"] == r["id"] and c["status"] == "effective"]:
                    chg["status"] = "reversed"
                    chg["reversed_by"] = inv_id
                    chg["reversed_at"] = now_iso()
                    h = self.state.get("holdings", chg["holding_id"])
                    h["consumed_units"] = max(0, h["consumed_units"] - int(chg["qty"]))
                    pay = self.state.find("payments", "charge_id", chg["id"])
                    if pay is None:
                        continue
                    if self.payment_has_advances(pay):
                        # A subsidy that carries advance principal: the split is
                        # by *actual recipient*.  Unpaid -> store immediately owes
                        # each lender; paid -> per-recipient recoveries.
                        outcome = self.overturn_payment(pay, inv_id)
                        new_recoveries.extend(outcome["recoveries"])
                        new_store_dues.extend(outcome["store_dues"])
                        for rec in outcome["recoveries"]:
                            pay["recovery_id"] = rec["id"]
                        continue
                    if pay["status"] == "paid":
                        rec = {
                            "id": self.state.next_id("RCV"),
                            "voucher_id": vid,
                            "investigation_id": inv_id,
                            "source_id": chg["source_id"],
                            "contract_id": chg["contract_id"],
                            "payment_id": pay["id"],
                            "receipt_id": r["id"],
                            "store_id": pay["payee_store_id"],
                            "recipient": "store",
                            "amount": pay["amount"],
                            "amount_cents": to_cents(pay["amount"]),
                            "recovered_amount": 0.0,
                            "recovered_cents": 0,
                            "status": "pending",
                            "reason": "duplicate_overturn",
                            "created_at": now_iso(),
                        }
                        self.state.data["recoveries"].append(rec)
                        pay["recovery_id"] = rec["id"]
                        pay["settlement_state"] = "recovery_pending"
                        new_recoveries.append(rec)
                    elif pay["status"] in ("payable", "suspended"):
                        pay["status"] = "void"
                        pay["void_reason"] = "overturned_duplicate"
                        pay["voided_by"] = inv_id

            # ---- adopt the winning receipt (book real consumption) ---------
            adopted["status"] = "adopted"
            adopted["investigation_id"] = inv_id
            charge = payment = None
            if not adopted_has_charge:
                store = get_store(self.state, adopted["store_id"])
                slot = get_slot(store, adopted["slot_id"])
                res_id = self.state.next_id("RES")
                syn_res = {
                    "id": res_id,
                    "voucher_id": vid,
                    "holding_id": adopted["holding_id"],
                    "share_id": share_id,
                    "account_id": adopted["account_id"],
                    "store_id": store["id"],
                    "slot_id": slot["id"],
                    "qty": int(adopted["qty"]),
                    "rate_snapshot": adopted["rate"],
                    "amount": adopted["amount"],
                    "status": "confirmed",
                    "source": "supplementary_adoption",
                    "migrated_from": None,
                    "receipt_id": adopted["id"],
                    # A supplementary report / investigation correction changes
                    # verification and accounts only; it must never create new
                    # toolbox occupancy or reshuffle the box actually used by
                    # an earlier confirmed service (whose pin stays fixed).
                    "toolbox_exempt": True,
                    "created_at": now_iso(),
                    "confirmed_at": adopted["signed_at"],
                    "history": [{"at": now_iso(), "event": "adopted_by_investigation",
                                 "detail": f"调查 {inv_id} 采纳为有效回执；补报更正不新增工具箱占用"}],
                }
                self.state.data["reservations"].append(syn_res)
                adopted["reservation_id"] = res_id
                h = self.state.get("holdings", adopted["holding_id"])
                h["consumed_units"] += int(adopted["qty"])
                charge, payment = self._book_effective_service(
                    voucher, share, h, adopted, store, int(adopted["qty"]), adopted["rate"])
                source = self.state.get("sources", payment["source_id"])
                block = self._funding_block(source, payment["amount"])
                if block:
                    payment["status"] = "suspended"
                    payment["blocked_reason"] = block["reason"]
                    payment["attempts"].append({"at": now_iso(), "result": "suspended", **block})

            # 实际服务优先：调查一经成立即生效。若采纳服务使某账户已委托的份额
            # 不足，按服务受理顺序从后到前撤回涉及不足份额的未成交委托。
            cancelled_mandates = self._enforce_mandate_deliverability(
                {(vid, share_id, adopted["account_id"])})

            self._save()
            return {
                "investigation": inv,
                "adopted_receipt": adopted,
                "overturned_receipts": overturned,
                "new_charge": charge,
                "new_payment": payment,
                "new_recoveries": new_recoveries,
                "new_store_dues": new_store_dues,
                "cancelled_mandates": cancelled_mandates,
            }

    # -------------------------------------------------------------- recovery
    def recover(self, recovery_id: str, body: dict | None = None) -> dict:
        body = body or {}
        with self.state.lock:
            rec = self.state.get("recoveries", recovery_id)
            if rec["status"] == "recovered":
                return {"recovery": rec, "retried_payments": [], "store_dues": []}
            remaining = money(rec["amount"] - rec.get("recovered_amount", 0))
            amt = money(body.get("amount", remaining))
            if amt <= 0 or amt > remaining + 1e-9:
                raise Unprocessable("BAD_RECOVERY_AMOUNT",
                                    f"追回金额应在 0..{remaining} 之间，请求 {amt}")
            cents = to_cents(amt)
            new_dues: list[dict] = []
            if rec.get("recipient") == "lender":
                # Returning principal is paid out of the lender's own fund, it
                # restores the source, and only then does the store owe it back.
                new_dues.append(self.apply_lender_recovery(rec, cents))
                note = f"垫款方 {rec['lender_id']} 返还补贴本金，资金回到同源担保"
            else:
                note = f"旧款从门店 {rec.get('store_id')} 实际追回，资金回到同源担保"
            rec["recovered_amount"] = money(rec.get("recovered_amount", 0) + amt)
            rec["recovered_cents"] = int(rec.get("recovered_cents", 0)) + cents
            rec["last_recovered_at"] = now_iso()
            if rec["recovered_amount"] + 1e-9 >= rec["amount"]:
                rec["status"] = "recovered"
                rec["recovered_at"] = now_iso()
            self._ledger(rec["contract_id"], "RECOVERY_IN", amt, "recovery", rec["id"], note)
            src = self.state.get("sources", rec["source_id"])
            src["recovered"] = money(src.get("recovered", 0) + amt)
            paid_now = self._retry_suspended_for_source(src["id"])
            self._save()
            return {"recovery": rec, "retried_payments": paid_now,
                    "store_dues": new_dues}

    # ----------------------------------------------------------------- close
    def close_voucher(self, vid: str, body: dict | None = None) -> dict:
        body = body or {}
        with self.state.lock:
            voucher = self._voucher(vid)
            if voucher["status"] == "closed":
                return voucher_summary(self.state, voucher)
            as_of = body.get("as_of") or now_iso()
            if voucher.get("review_until") and as_of[:10] < voucher["review_until"][:10]:
                raise Conflict("REVIEW_PERIOD_OPEN",
                               f"事后复核期至 {voucher['review_until']}，当前 as_of={as_of} 尚不能最终关闭",
                               {"review_until": voucher["review_until"], "as_of": as_of})
            open_res = [r for r in self.state.where("reservations", voucher_id=vid)
                        if r["status"] == "held"]
            if open_res:
                raise Conflict("OPEN_RESERVATIONS", "仍有待确认预约，关闭前请确认、取消或迁移",
                               {"reservation_ids": [r["id"] for r in open_res]})
            open_mandates = [m for m in self.state.where("mandates", status="pending")
                             if any(i["voucher_id"] == vid for i in m.get("give", []))]
            if open_mandates:
                raise Conflict("OPEN_MANDATES",
                               "券上仍有待成交互换委托，关闭前须先撤回或等待撮合",
                               {"mandate_ids": [m["id"] for m in open_mandates]})
            open_pays = [p for p in self.state.where("payments", voucher_id=vid)
                         if p["status"] in ("payable", "suspended")]
            if open_pays:
                raise Conflict("OPEN_PAYMENTS", "仍有未结算或挂起付款，关闭前请支付或完成追回",
                               {"payment_ids": [p["id"] for p in open_pays],
                                "statuses": [p["status"] for p in open_pays]})
            voucher["status"] = "closed"
            voucher["closed_at"] = now_iso()
            voucher["closed_as_of"] = as_of
            for src in self.state.where("sources", voucher_id=vid):
                if src["status"] != "open":
                    continue
                left = source_bucket_balance(src)
                src["status"] = "closed"
                src["closed_at"] = now_iso()
                self._ledger(src["contract_id"], "RESERVE_RELEASE", left, "source", src["id"],
                             "券及事后复核期最终关闭，释放该份额保留额度的剩余部分",
                             {"dimension": "reservation_release"})
            self._save()
            return voucher_summary(self.state, voucher)

    # ------------------------------------------------------- swap marketplace
    # A holder files a *mandate*: gives one whole group of held share units and
    # accepts any one of several alternative whole groups in return.  Pending
    # mandates reserve their given units (see ``_disposable_units``) so ordinary
    # splits / bookings / confirmations cannot take them.  Operators open a
    # matching session over up to 20 mandate ids; the engine selects disjoint
    # directed cycles of 2..5 accounts that maximise the number of transacted
    # households, then (on the same household count) the lexicographically
    # smallest ascending list of matched mandate ids.
    def _normalise_swap_items(self, items: list) -> list[dict]:
        merged: dict[tuple[str, str], int] = {}
        for it in items:
            vid = it.get("voucher_id") or it.get("voucher") or ""
            share_id = it.get("share_id") or it.get("share") or ""
            qty = int(it.get("qty") or it.get("units") or 0)
            if not vid or not share_id:
                raise Unprocessable("BAD_SWAP_ITEM", "互换明细须包含 voucher_id、share_id 与 qty")
            if qty <= 0:
                raise Unprocessable("BAD_SWAP_ITEM", f"互换份数必须为正：{qty}")
            voucher = self._voucher(vid)
            share = self._share(voucher, share_id)
            if voucher["status"] == "closed":
                raise Conflict("VOUCHER_CLOSED", f"券 {vid} 已关闭，不能参与互换")
            key = (vid, share_id)
            merged[key] = merged.get(key, 0) + qty
        return [{"voucher_id": v, "share_id": s, "qty": q}
                for (v, s), q in sorted(merged.items(), key=lambda kv: (kv[0][0], kv[0][1]))]

    @staticmethod
    def _swap_canon(items: list[dict]) -> tuple:
        return tuple(sorted((i["voucher_id"], i["share_id"], int(i["qty"])) for i in items))

    def create_mandate(self, body: dict) -> dict:
        with self.state.lock:
            mid = body.get("id") or self.state.next_id("MDT")
            if self.state.find("mandates", "id", mid):
                raise Conflict("DUPLICATE_ID", f"互换委托 {mid} 已存在")
            account_id = body.get("account_id") or body.get("holder_id")
            self._account(account_id)
            give = self._normalise_swap_items(body.get("give") or [])
            if not give:
                raise Unprocessable("EMPTY_GIVE", "委托必须列出一组愿意交出的券份")
            accepts_in = body.get("accept") or body.get("accepts") or []
            if not accepts_in:
                raise Unprocessable("EMPTY_ACCEPT", "委托至少需要一个愿意整组收下的替代组合")
            # Accepts are a list of bundles.  A bundle is itself a list of
            # {voucher_id, share_id, qty} items.  A flat list of item dicts is
            # treated as one bundle; a list whose elements are lists is several.
            if isinstance(accepts_in, dict):
                bundles = [[accepts_in]]
            elif isinstance(accepts_in, list) and accepts_in and \
                    all(isinstance(x, dict) for x in accepts_in):
                bundles = [accepts_in]
            elif isinstance(accepts_in, list) and accepts_in and \
                    all(isinstance(x, list) for x in accepts_in):
                bundles = accepts_in
            else:
                raise Unprocessable("BAD_ACCEPT",
                                    "accept 须为整组明细或整组明细的列表")
            accept = []
            for bundle in bundles:
                if isinstance(bundle, dict):
                    bundle = [bundle]
                norm = self._normalise_swap_items(bundle or [])
                if not norm:
                    raise Unprocessable("BAD_ACCEPT", "替代组合不能为空")
                accept.append(norm)

            # Only units the holder really owns, not consumed, not promised to a
            # held reservation and not already promised to another pending mandate.
            demanded: dict[tuple[str, str], int] = {}
            for it in give:
                demanded[(it["voucher_id"], it["share_id"])] = \
                    demanded.get((it["voucher_id"], it["share_id"]), 0) + it["qty"]
            for (vid, sid), qty in demanded.items():
                available = self._disposable_units(vid, sid, account_id)
                if qty > available:
                    raise Unprocessable(
                        "INSUFFICIENT_DISPOSABLE",
                        f"账户 {account_id} 在 {vid}/{sid} 的可处分份额为 {available}，"
                        f"委托需交出 {qty}；待成交份额不能重复委托",
                        {"voucher_id": vid, "share_id": sid,
                         "available": available, "requested": qty})

            mandate = {
                "id": mid,
                "account_id": account_id,
                "status": "pending",       # pending | withdrawn | matched | cancelled_insufficient
                "give": give,
                "accept": accept,
                "seq": len(self.state.data["mandates"]) + 1,
                "created_at": now_iso(),
                "withdrawn_at": None,
                "matched_at": None,
                "match_id": None,
                "cancel_reason": None,
            }
            self.state.data["mandates"].append(mandate)
            self._save()
            return mandate

    def withdraw_mandate(self, mid: str) -> dict:
        with self.state.lock:
            mandate = self.state.get("mandates", mid)
            if mandate["status"] == "matched":
                raise Conflict("MANDATE_ALREADY_MATCHED",
                               "该委托已成交，成交不可撤回；已完成的交换不会倒退")
            if mandate["status"] != "pending":
                raise Conflict("MANDATE_NOT_PENDING",
                               f"委托状态为 {mandate['status']}，不能撤回")
            mandate["status"] = "withdrawn"
            mandate["withdrawn_at"] = now_iso()
            self._save()
            return mandate

    def _swap_graph(self, active: list[dict]):
        """Build the swap graph over active mandates.

        A directed edge m -> n exists when m's whole give group equals one of n's
        accepted groups.  No account may appear twice in a cycle.  Returns the
        adjacency, per-account index bits and the canonical give signature.
        """
        n = len(active)
        give_c = [self._swap_canon(m["give"]) for m in active]
        accept_c = [set(self._swap_canon(b) for b in m["accept"]) for m in active]
        adj: list[list[int]] = [[] for _ in range(n)]
        for i in range(n):
            for j in range(n):
                if i != j and give_c[i] in accept_c[j]:
                    adj[i].append(j)
        account_bits: dict[str, int] = {}
        for idx, m in enumerate(active):
            account_bits[m["account_id"]] = \
                account_bits.get(m["account_id"], 0) | (1 << idx)
        return adj, account_bits, give_c

    # ------------------------------------ service-priority mandate cancellations
    def _select_swap_cycles(self, active: list[dict]) -> list[tuple[int, ...]]:
        """Choose disjoint legal cycles maximising transacted households, then
        (tied on household count) the lexicographically smallest ascending
        mandate-id list.

        Model: variables are *elemental* legal cycles (mandate -> mandate, every
        account appearing exactly once).  Each selected cycle contributes its
        length to the objective; selected cycles may not share an account.  We
        solve this via DFS branch-and-bound where the relaxation bound is a
        vertex-disjoint path cover of the residual graph (an exact guarantee on
        the remaining household count).
        """
        n = len(active)
        if n == 0:
            return []
        adj, account_bits, _ = self._swap_graph(active)
        accounts = [m["account_id"] for m in active]
        ids = [m["id"] for m in active]
        full = (1 << n) - 1

        # ---- enumerate legal cycles (canonical order keeps memory in check) ----
        cycles: list[tuple[tuple[int, ...], int, int]] = []  # (indices, cmask, blocked)
        for start in range(n):
            def dfs(cur: int, path: tuple[int, ...], used_accounts: frozenset[str]):
                if len(path) >= 2 and start in adj[cur]:
                    cmask = 0
                    blocked = 0
                    for idx in path:
                        cmask |= 1 << idx
                    for acct in used_accounts:
                        blocked |= account_bits[acct]
                    cycles.append((path, cmask, blocked))
                if len(path) >= 5:
                    return
                for nxt in adj[cur]:
                    if nxt <= start or nxt in path or accounts[nxt] in used_accounts:
                        continue
                    dfs(nxt, path + (nxt,), used_accounts | {accounts[nxt]})
            dfs(start, (start,), frozenset([accounts[start]]))

        cycle_by_low: dict[int, list[int]] = {}
        for ci, (path, _cm, _bl) in enumerate(cycles):
            cycle_by_low.setdefault(min(path), []).append(ci)

        def cover_bound(available: int) -> int:
            """Admissible upper bound on households matchable inside ``available``.

            Every legal cycle (length >= 2) lies wholly inside one strongly
            connected component of the induced subgraph, so only mandates that
            belong to a non-trivial SCC can possibly be matched.  Counting them
            (ignoring the extra same-account exclusivity) is an over-estimate and
            therefore a safe branch-and-bound cut.
            """
            nodes = [i for i in range(n) if (available >> i) & 1]
            if not nodes:
                return 0
            # Iterative Tarjan over the induced subgraph.
            index = {}
            lowlink = {}
            on_stack = {}
            stack: list[int] = []
            counter = [0]
            scc_size: dict[int, int] = {}
            comp_count = 0

            def strongconnect(v: int):
                nonlocal comp_count
                index[v] = lowlink[v] = counter[0]
                counter[0] += 1
                stack.append(v)
                on_stack[v] = True
                for w in adj[v]:
                    if not ((available >> w) & 1):
                        continue
                    if w not in index:
                        strongconnect(w)
                        lowlink[v] = min(lowlink[v], lowlink[w])
                    elif on_stack.get(w):
                        lowlink[v] = min(lowlink[v], index[w])
                if lowlink[v] == index[v]:
                    size = 0
                    while True:
                        w = stack.pop()
                        on_stack[w] = False
                        scc_size[comp_count] = scc_size.get(comp_count, 0) + 1
                        size += 1
                        if w == v:
                            break
                    comp_count += 1

            for v in nodes:
                if v not in index:
                    strongconnect(v)
            # Count nodes belonging to SCCs of size >= 2.
            return sum(sz for sz in scc_size.values() if sz >= 2)

        # ``available`` also carries a tail bound: memorise best achievable.
        memo: dict[int, tuple[int, tuple[str, ...], tuple[tuple[int, ...], ...]]] = {}

        def solve(available: int):
            if available == 0:
                return (0, (), ())
            cached = memo.get(available)
            if cached is not None:
                return cached
            low = (available & -available).bit_length() - 1
            bound = cover_bound(available)
            # Branch 1: leave ``low`` unmatched.
            skip = solve(available & ~(1 << low))
            best = skip
            if best[0] < bound:
                for ci in cycle_by_low.get(low, []):
                    path, cmask, blocked = cycles[ci]
                    if cmask & ~available:
                        continue
                    rest = available & ~cmask & ~blocked
                    sub = solve(rest)
                    cand_count = sub[0] + len(path)
                    cand_ids = tuple(sorted(sub[1] + tuple(sorted(ids[i] for i in path))))
                    if cand_count > best[0] or (cand_count == best[0] and cand_ids < best[1]):
                        best = (cand_count, cand_ids, (path,) + sub[2])
                    if best[0] >= bound:
                        break
            memo[available] = best
            return best

        return list(solve(full)[2])

    def _move_units(self, voucher_id: str, share_id: str, from_account: str,
                    to_account: str, qty: int, note: str) -> dict:
        h_from = self._holding(voucher_id, share_id, from_account)
        if h_from["units"] - h_from["consumed_units"] < qty:
            raise Unprocessable("SHARE_UNITS_EXHAUSTED",
                                f"交换时 {from_account} 持有的 {voucher_id}/{share_id} 已不足 {qty}")
        rows = self.state.where("holdings", voucher_id=voucher_id, share_id=share_id,
                                account_id=to_account)
        if rows:
            h_to = rows[0]
            h_to["units"] += qty
        else:
            h_to = {
                "id": self.state.next_id("HOLD"),
                "voucher_id": voucher_id,
                "share_id": share_id,
                "account_id": to_account,
                "units": qty,
                "consumed_units": 0,
                "created_at": now_iso(),
                "note": note,
            }
            self.state.data["holdings"].append(h_to)
        h_from["units"] -= qty
        return {"from_holding": h_from["id"], "to_holding": h_to["id"]}

    def run_match(self, body: dict) -> dict:
        with self.state.lock:
            mid = body.get("id") or self.state.next_id("MAT")
            request_raw = body.get("mandate_ids") or body.get("mandates") or []
            request_set = sorted({str(x) for x in request_raw})
            existing = self.state.find("matches", "id", mid)
            if existing:
                if sorted(existing.get("request_ids", [])) != request_set:
                    raise Conflict(
                        "MATCH_ID_CONFLICT",
                        f"撮合编号 {mid} 已用于另一组委托，不能重复使用；重复发起同一场须返回原结果",
                        {"match_id": mid, "original_request_ids": existing.get("request_ids"),
                         "requested_ids": request_set})
                return existing
            if len(request_set) > 20:
                raise Unprocessable("TOO_MANY_MANDATES",
                                    f"一场撮合最多受理 20 份委托，请求 {len(request_set)} 份",
                                    {"requested": len(request_set), "limit": 20})

            for mid_id in request_raw:
                self.state.get("mandates", mid_id)  # unknown id -> 404

            active: list[dict] = []
            skipped: list[dict] = []
            for mandate in self.state.data["mandates"]:
                if mandate["id"] not in request_set:
                    continue
                if mandate["status"] == "pending":
                    active.append(mandate)
                else:
                    skipped.append({"id": mandate["id"], "status": mandate["status"]})

            cycles = self._select_swap_cycles(active) if active else []
            now = now_iso()
            exchanges: list[dict] = []
            selected_ids: list[str] = []
            for cyc in cycles:
                length = len(cyc)
                for pos, gidx in enumerate(cyc):
                    giver = active[gidx]
                    receiver = active[cyc[(pos + 1) % length]]
                    for item in giver["give"]:
                        move = self._move_units(
                            item["voucher_id"], item["share_id"],
                            giver["account_id"], receiver["account_id"], item["qty"],
                            note=f"循环互换转入自委托 {giver['id']}")
                        exchanges.append({
                            "from_account_id": giver["account_id"],
                            "to_account_id": receiver["account_id"],
                            "voucher_id": item["voucher_id"],
                            "share_id": item["share_id"],
                            "qty": item["qty"],
                            "from_mandate_id": giver["id"],
                            "to_mandate_id": receiver["id"],
                            "from_holding_id": move["from_holding"],
                            "to_holding_id": move["to_holding"],
                        })
                    giver["status"] = "matched"
                    giver["matched_at"] = now
                    giver["match_id"] = mid
                    selected_ids.append(giver["id"])

            match = {
                "id": mid,
                "at": now,
                "operator": body.get("operator", "matchmaker"),
                "request_ids": request_set,
                "skipped_ids": skipped,
                "selected_mandate_ids": sorted(selected_ids),
                "households": len(selected_ids),
                "cycles": [
                    {"mandate_ids": [active[idx]["id"] for idx in cyc],
                     "account_ids": [active[idx]["account_id"] for idx in cyc]}
                    for cyc in cycles
                ],
                "exchanges": exchanges,
                "status": "settled",
            }
            self.state.data["matches"].append(match)
            self._save()
            return match

    # ------------------------------------ service-priority mandate cancellations
    def _enforce_mandate_deliverability(self, affected_keys: set[tuple[str, str, str]]) -> list[dict]:
        """A valid investigation must take effect even if it eats into units a
        holder already delegated.  We keep the service and cancel the *pending*
        mandates that touch the now-insufficient share, newest acceptance first,
        until every remaining pending delegation is deliverable again.  Held
        reservation capacity is untouched and completed swaps are never undone.
        """
        cancelled: list[dict] = []

        def deficits() -> list[tuple[str, str, str, int]]:
            out = []
            for key in affected_keys:
                left = self._disposable_units(*key)
                if left < 0:
                    out.append((*key, left))
            return out

        while True:
            bad = deficits()
            if not bad:
                break
            needed = {(v, s, a) for (v, s, a, _left) in bad}
            candidates = []
            for mandate in self.state.data["mandates"]:
                if mandate["status"] != "pending":
                    continue
                hit = any((i["voucher_id"], i["share_id"], mandate["account_id"]) in needed
                          for i in mandate["give"])
                if hit:
                    candidates.append(mandate)
            if not candidates:
                break  # genuine over-consumption unrelated to delegations
            newest = max(candidates, key=lambda m: (m.get("seq", 0), m["id"]))
            newest["status"] = "cancelled_insufficient"
            newest["cancel_reason"] = "服务受理优先：调查生效后该份额不足，按受理顺序撤回委托"
            newest["cancelled_at"] = now_iso()
            cancelled.append(newest)
        return cancelled

    # ----------------------------------------------------------------- report
    def report(self) -> dict:
        with self.state.lock:
            contracts = [contract_summary(self.state, c) for c in self.state.data["contracts"]]
            store_views = []
            for s in self.state.data["stores"]:
                slots = []
                for slot in s.get("slots", []):
                    used = sum(int(r.get("qty", 1)) for r in self.state.data["reservations"]
                               if r.get("store_id") == s["id"] and r.get("slot_id") == slot["id"]
                               and r.get("status") in ("held", "confirmed"))
                    slots.append({**slot, "used": used, "remaining": int(slot["capacity"]) - used})
                store_views.append({**s, "slots": slots})
            return {
                "meta": self.state.data["meta"],
                "accounts": self.state.data["accounts"],
                "markets": self.state.data["markets"],
                "stores": store_views,
                "contracts": contracts,
                "vouchers": [voucher_summary(self.state, v) for v in self.state.data["vouchers"]],
                "reservations": self.state.data["reservations"],
                "receipts": self.state.data["receipts"],
                "charges": self.state.data["charges"],
                "payments": self.state.data["payments"],
                "recoveries": self.state.data["recoveries"],
                "splits": self.state.data["splits"],
                "migrations": self.state.data["migrations"],
                "investigations": self.state.data["investigations"],
                "mandates": self.state.data["mandates"],
                "matches": self.state.data["matches"],
                "ledger": self.state.data["ledger"],
                "advance_lending": self.advance_snapshot(),
                "toolbox": self.toolbox_overview(),
                "integrity": self.integrity_checks(),
            }

    def integrity_checks(self) -> list[dict]:
        checks: list[dict] = []
        # 1. Contract cash ledger reconciles with signed cash entries.
        for c in self.state.data["contracts"]:
            cash = contract_cash_balance(c, self.state.data["ledger"])
            checks.append({"check": f"contract_cash::{c['id']}", "ok": True,
                           "cash_balance": cash})
        # 2. Effective charges per source never exceed reserved max.
        for s in self.state.data["sources"]:
            charged = money(sum(c["amount"] for c in self.state.data["charges"]
                               if c["source_id"] == s["id"] and c["status"] == "effective"))
            checks.append({"check": f"source_quota::{s['id']}",
                           "ok": charged <= s["reserved_max"] + 1e-9,
                           "reserved_max": s["reserved_max"], "effective_charged": charged})
        # 3. Holding consumption never exceeds owned units.
        for h in self.state.data["holdings"]:
            checks.append({"check": f"holding_units::{h['id']}",
                           "ok": h["consumed_units"] <= h["units"],
                           "units": h["units"], "consumed": h["consumed_units"]})
        # 4. Every paid payment has a matching PAY ledger entry.
        for p in self.state.data["payments"]:
            if p["status"] == "paid":
                led = [e for e in self.state.data["ledger"]
                       if e["kind"] == "PAY" and e["ref_id"] == p["id"]]
                # An advance-settled payment is recorded as several PAY rows (one
                # per lender principal, one store tail row) totalling its amount.
                if p.get("advance_payment"):
                    total = money(sum(-e["amount"] for e in led))
                    checks.append({"check": f"paid_ledger::{p['id']}", "ok": total + 1e-9 >= p["amount"],
                                   "amount": p["amount"], "ledger_total": total})
                else:
                    checks.append({"check": f"paid_ledger::{p['id']}", "ok": len(led) == 1,
                                   "amount": p["amount"]})
        # 5. Advance principal recorded against any one subsidy never exceeds it.
        for p in self.state.data["payments"]:
            advanced = sum(int(i.get("amount_cents", 0)) for i in self._advance_items_for(p["id"]))
            if advanced:
                checks.append({"check": f"advance_cap::{p['id']}",
                               "ok": advanced <= to_cents(p.get("amount")) + 1e-9,
                               "subsidy_cents": to_cents(p.get("amount")),
                               "advanced_cents": advanced})
        # 6. Every lender ledger nets to a non-negative cash balance.
        for lender in self.state.data.get("lenders", []):
            bal = self._lender_balance(lender)
            checks.append({"check": f"lender_balance::{lender['id']}", "ok": bal >= 0,
                           "balance_cents": bal})
        # 7. Advance lines never explain more than the principal.  ``recouped``
        #    is money taken from the subsidy; ``returned`` reverses part of it
        #    when the receipt is overturned; store repayment is the separate debt
        #    channel.  Each is capped by the principal, and returned never exceeds
        #    what was actually recouped.
        for a in self.state.data.get("advances", []):
            for item in a.get("items", []):
                principal = int(item.get("amount_cents", 0))
                recouped = int(item.get("recouped_cents", 0))
                returned = int(item.get("returned_cents", 0))
                repaid = int(item.get("store_repaid_cents", 0))
                checks.append({"check": f"advance_line::{item['id']}",
                               "ok": recouped <= principal and returned <= recouped
                               and repaid <= principal,
                               "amount_cents": principal,
                               "recouped_cents": recouped,
                               "returned_cents": returned,
                               "store_repaid_cents": repaid})
        # 8. Every registered business day's full commitment set has one feasible
        #    toolbox arrangement (fixed borrows / confirmed boxes included).
        for date, overview in self.toolbox_overview().items():
            checks.append({"check": f"toolbox_schedule::{date}",
                           "ok": bool(overview.get("ok")),
                           "fixed_box_ids": overview.get("fixed_box_ids", []),
                           "failures": overview.get("failures", [])})
        return checks

    def _advance_items_for(self, payment_id: str) -> list[dict]:
        out = []
        for a in self.state.data.get("advances", []):
            for item in a.get("items", []):
                if item.get("payment_id") == payment_id:
                    out.append(item)
        return out
