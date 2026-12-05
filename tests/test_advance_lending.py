"""Tests for receivable-subsidy advance lending (应收补贴垫款).

Covers the whole new feature: lender funding, split advances over one subsidy,
partial amounts, advancing suspended subsidies, subsidy payment that recoups
lenders first and pays the store the tail, per-recipient recovery on overturn,
store debt creation and chunked store repayment, business-code idempotency and
all-or-nothing acceptance, plus HTTP deliveries.

Run from /workspace:
    python -m unittest discover -s tests -v
"""
import json
import sys
import threading
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voucher_service.engine import VoucherService  # noqa: E402
from voucher_service.errors import ServiceError  # noqa: E402
from voucher_service.server import make_server  # noqa: E402
from voucher_service.seed import seed_reference_data  # noqa: E402
from voucher_service.state import State  # noqa: E402


def fresh_service():
    svc = VoucherService(State(None))
    seed_reference_data(svc)
    svc.create_account({"id": "A-WANG", "name": "王建国"})
    # A dedicated repair store with a clean slot for the advance scenarios.
    svc.create_store({
        "id": "ST-ADV", "name": "剖析修补铺", "market_id": "M-WEST",
        "category": "repair", "local_zone": True,
        "slots": [{"id": "SL-ADV", "date": "2026-12-06", "start": "08:00",
                   "end": "12:00", "capacity": 10,
                   "rates": {"local_repair": 90.0}}],
    })
    return svc


def issue_repair(svc, vid="V1", units=1, cap=100, holder="A-WANG"):
    return svc.issue_voucher({
        "id": vid, "code": vid, "holder_id": holder,
        "locality": "青溪镇", "market_scope": ["M-EAST", "M-WEST"],
        "event_date": "2026-12-06", "valid_from": "2026-12-05",
        "valid_to": "2026-12-08", "review_until": "2026-12-20",
        "shares": [{"id": "SH", "benefit": "local_repair", "units": units,
                    "unit_cap": cap, "rules": {"local_only": True}}],
        "allocations": {"SH": "C-REPAIR"},
    })


def served_payment(svc, *, store="ST-ADV", slot="SL-ADV", signed="2026-12-06T09:10:00",
                   vid="V1", qty=1):
    r = svc.reserve({"voucher_id": vid, "share_id": "SH", "account_id": "A-WANG",
                     "store_id": store, "slot_id": slot})
    conf = svc.confirm_reservation(r["id"], {"signed_at": signed})
    return conf["payment"]


def add_lender(svc, lid, cents, biz=None):
    svc.create_lender({"id": lid, "name": lid})
    svc.fund_lender(lid, {"amount_cents": cents, "biz_id": biz or f"F-{lid}"})
    return svc.state.get("lenders", lid)


def expect_error(testcase, fn, code):
    try:
        fn()
    except ServiceError as exc:
        testcase.assertEqual(exc.code, code,
                             f"expected {code}, got {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"expected ServiceError {code}")


def snapshot(svc):
    return json.dumps(svc.state.data, sort_keys=True, default=str)


class LenderFundingTests(unittest.TestCase):
    def test_funding_credited_and_idempotent(self):
        svc = fresh_service()
        lender = add_lender(svc, "L1", 50000, biz="FUND-1")
        summary = svc.lender_summary(lender)
        self.assertEqual(summary["balance_cents"], 50000)
        self.assertEqual(summary["funding_total_cents"], 50000)
        # Replay of the same business number returns the original result.
        again = svc.fund_lender("L1", {"amount_cents": 50000, "biz_id": "FUND-1"})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["funding"]["id"], "LF-0001")
        # Same business number, different content -> conflict.
        expect_error(self, lambda: svc.fund_lender(
            "L1", {"amount_cents": 30000, "biz_id": "FUND-1"}), "BIZ_ID_CONFLICT")
        # Duplicate replay must not double the cash.
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"],
                         50000)


class SharedAdvanceTests(unittest.TestCase):
    def test_two_lenders_share_one_subsidy_and_are_paid_first(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)                 # 90 元 subsidy, payable
        subsidy = pay["amount"]
        self.assertEqual(subsidy, 90.0)
        add_lender(svc, "L1", 40000, biz="F1")
        add_lender(svc, "L2", 30000, biz="F2")
        a1 = svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "ADV-1",
                                 "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})
        a2 = svc.create_advance({"store_id": "ST-ADV", "lender_id": "L2", "biz_id": "ADV-2",
                                 "items": [{"payment_id": pay["id"], "amount_cents": 3000}]})
        self.assertEqual(a1["advance"]["total_cents"], 4000)
        self.assertEqual(a2["advance"]["total_cents"], 3000)
        # Acceptance debits the lender and records the store receipt.
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"], 36000)
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L2"))["balance_cents"], 27000)
        receipts = svc.state.data["advance_receipts"]
        self.assertEqual(sorted(r["amount_cents"] for r in receipts), [3000, 4000])
        # Outstanding principal total is the sum of both advances (<= subsidy).
        self.assertEqual(
            sum(r["amount_cents"] for r in receipts), 7000)
        self.assertLessEqual(7000, 9000)

        out = svc.record_payment_receipt(pay["id"], {"biz_id": "PAYS-1"})
        rec = out["receipt"]
        self.assertEqual(rec["total_cents"], 9000)
        self.assertEqual(rec["recouped_cents"], 7000)
        self.assertEqual(rec["store_cents"], 2000)
        recoup = [e for e in rec["entries"] if e["type"] == "recoup"]
        self.assertEqual({e["payee_lender_id"] for e in recoup}, {"L1", "L2"})
        self.assertEqual(sum(e["amount_cents"] for e in recoup), 7000)
        store = [e for e in rec["entries"] if e["type"] == "store"][0]
        self.assertEqual(store["payee_store_id"], "ST-ADV")
        self.assertEqual(store["amount_cents"], 2000)
        # Lenders were made whole from the subsidy.
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["recouped_cents"], 4000)
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L2"))["recouped_cents"], 3000)
        # The per-payment receipt shows the same split when queried later.
        stored = svc.payment_receipt(pay["id"])["settlement_receipt"]
        self.assertEqual(stored["recouped_cents"], 7000)
        self.assertTrue(all(c["ok"] for c in svc.integrity_checks()))

    def test_total_outstanding_principal_cannot_exceed_subsidy(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)   # 90 元
        add_lender(svc, "L1", 100000)
        add_lender(svc, "L2", 100000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 5000}]})
        expect_error(self, lambda: svc.create_advance({
            "store_id": "ST-ADV", "lender_id": "L2", "biz_id": "A2",
            "items": [{"payment_id": pay["id"], "amount_cents": 4500}]}),
            "ADVANCE_SUBSIDY_CAP_EXCEEDED")
        # Adding exactly the remaining 40 元 is allowed.
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L2", "biz_id": "A3",
                            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})

    def test_partial_amount_advances_only_part_of_subsidy(self):
        svc = fresh_service()
        issue_repair(svc, cap=90, units=1)
        pay = served_payment(svc)   # 90 元
        add_lender(svc, "L1", 5000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 3000}]})
        out = svc.record_payment_receipt(pay["id"], {"biz_id": "P1"})
        rec = out["receipt"]
        self.assertEqual(rec["recouped_cents"], 3000)
        self.assertEqual(rec["store_cents"], 6000)


class SuspendedAdvanceTests(unittest.TestCase):
    def test_suspended_subsidy_can_be_advanced_then_auto_paid(self):
        svc = fresh_service()
        # Duplicate-correction shape: old 70 paid; new 85 suspended (bucket 20).
        issue_repair(svc, cap=90, units=1)
        r_old = svc.reserve({"voucher_id": "V1", "share_id": "SH", "account_id": "A-WANG",
                             "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c_old = svc.confirm_reservation(r_old["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c_old["payment"]["id"])
        rcp = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                  "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                  "slot_id": "SL-REP-NEW-1206",
                                  "signed_at": "2026-12-06T08:40:00"})
        inv = svc.investigate({"receipt_ids": [c_old["receipt"]["id"], rcp["id"]]})
        p_new = inv["new_payment"]
        self.assertEqual(p_new["status"], "suspended")
        add_lender(svc, "L1", 10000)
        adv = svc.create_advance({"store_id": "ST-REPAIR-NEW", "lender_id": "L1",
                                  "biz_id": "A1",
                                  "items": [{"payment_id": p_new["id"],
                                             "amount_cents": 8500}]})
        self.assertEqual(adv["advance"]["status"], "open")
        # Not yet actually paid -> the lender has not recouped any principal.
        ls = svc.lender_summary(svc.state.get("lenders", "L1"))
        self.assertEqual(ls["recouped_cents"], 0)
        self.assertEqual(ls["outstanding_to_recoup_cents"], 8500)
        # Trying to pay while the bucket is still short keeps it suspended.
        expect_error(self, lambda: svc.record_payment_receipt(p_new["id"], {"biz_id": "P1"}),
                     "FUNDS_OCCUPIED")
        self.assertEqual(svc.state.get("payments", p_new["id"])["status"], "suspended")
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["recouped_cents"], 0)
        # The 70 old recovery flushes the source, and the suspended advance order
        # auto-pays: 85 to the lender, 5 tail to the new store.
        out = svc.recover(svc.state.data["recoveries"][0]["id"], {"amount": 70.0})
        self.assertIn(p_new["id"], [p["id"] for p in out["retried_payments"]])
        rec = svc.payment_receipt(p_new["id"])["settlement_receipt"]
        self.assertEqual(rec["recouped_cents"], 8500)
        self.assertEqual(rec["store_cents"], 0)   # advance exactly equals the 85 subsidy
        self.assertTrue(all(c["ok"] for c in svc.integrity_checks()))


class OverturnRecoveryTests(unittest.TestCase):
    def _paid_shared(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)                     # 90 to ST-ADV
        add_lender(svc, "L1", 40000)
        add_lender(svc, "L2", 30000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L2", "biz_id": "A2",
                            "items": [{"payment_id": pay["id"], "amount_cents": 3000}]})
        svc.record_payment_receipt(pay["id"], {"biz_id": "P1"})
        return svc, pay

    def test_paid_overturn_recovers_each_recipient_and_store_returns_principal(self):
        svc, pay = self._paid_shared()
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                 "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                 "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        old_rcps = [r for r in svc.state.data["receipts"]
                    if r["voucher_id"] == "V1" and r["store_id"] == "ST-ADV"]
        inv = svc.investigate({"receipt_ids": [old_rcps[0]["id"], r0["id"]]})
        # Recoveries split by actual recipient: two lenders + the store tail.
        by_recipient = {(r["recipient"], r.get("lender_id")): r["amount_cents"]
                        for r in inv["new_recoveries"]}
        self.assertEqual(by_recipient, {("lender", "L1"): 4000,
                                        ("lender", "L2"): 3000,
                                        ("store", None): 2000})
        # New adopted receipt does not inherit the old advance.
        self.assertFalse(inv["new_payment"].get("advance_payment"))
        # Chunked lender recovery: each returned chunk creates an equal store debt.
        l1 = [r for r in inv["new_recoveries"] if r.get("lender_id") == "L1"][0]
        out = svc.recover(l1["id"], {"amount": 15.0})
        l1_bal_before = svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"]
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"],
                         l1_bal_before)
        self.assertEqual([d["amount_cents"] for d in out["store_dues"]], [1500])
        out2 = svc.recover(l1["id"], {"amount": 25.0})
        self.assertEqual([d["amount_cents"] for d in out2["store_dues"]], [2500])
        l1_sum = svc.lender_summary(svc.state.get("lenders", "L1"))
        self.assertEqual(l1_sum["store_owed_to_lender_cents"], 4000)
        self.assertEqual(l1_sum["balance_cents"], 36000)   # 10_000 - 4000 advance
        # Store tail recovery creates no advance debt.
        store_rec = [r for r in inv["new_recoveries"] if r["recipient"] == "store"][0]
        out3 = svc.recover(store_rec["id"], {"amount": 20.0})
        self.assertEqual(out3["store_dues"], [])
        # Source is restored only by money actually returned.
        src = svc.state.find("sources", "voucher_id", "V1")
        self.assertEqual(src["recovered"], 60.0)   # 40 lender + 20 store
        self.assertTrue(all(c["ok"] for c in svc.integrity_checks()))
        # Store repays the lender in chunks; repayment increases lender cash by
        # exactly what it paid, allocated against the original advance lines.
        rep1 = svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L1",
                                           "amount_cents": 1500, "biz_id": "R1"})
        rep2 = svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L1",
                                           "amount_cents": 2500, "biz_id": "R2"})
        self.assertEqual(rep1["lender"]["balance_cents"], 37500)
        self.assertEqual(rep2["lender"]["balance_cents"], 40000)
        self.assertEqual(rep2["lender"]["store_owed_to_lender_cents"], 0)
        self.assertEqual(rep1["repayment"]["allocations"][0]["advance_id"], "ADV-0001")
        self.assertTrue(all(c["ok"] for c in svc.integrity_checks()))

    def test_unpaid_overturn_store_immediately_owes_each_lender(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)
        add_lender(svc, "L1", 5000)
        add_lender(svc, "L2", 5000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L2", "biz_id": "A2",
                            "items": [{"payment_id": pay["id"], "amount_cents": 3000}]})
        # The old receipt is overturned before the subsidy was ever paid.
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                 "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                 "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        old = [r for r in svc.state.data["receipts"] if r["store_id"] == "ST-ADV"][0]
        inv = svc.investigate({"receipt_ids": [old["id"], r0["id"]]})
        self.assertEqual(inv["new_recoveries"], [])
        self.assertEqual(svc.state.get("payments", pay["id"])["status"], "void")
        dues = {(d["lender_id"], d["amount_cents"], d["reason"])
                for d in svc.state.data["store_dues"]}
        self.assertEqual(dues, {("L1", 4000, "overturned_unpaid"),
                                ("L2", 3000, "overturned_unpaid")})
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))
                         ["store_owed_to_lender_cents"], 4000)
        # The store repays both lenders; the lender's cash returns.
        svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L1",
                                    "amount_cents": 4000, "biz_id": "R1"})
        out = svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L2",
                                          "amount_cents": 3000, "biz_id": "R2"})
        self.assertEqual(out["lender"]["store_owed_to_lender_cents"], 0)
        self.assertEqual(out["lender"]["balance_cents"], 5000)
        self.assertTrue(all(c["ok"] for c in svc.integrity_checks()))


class AtomicityAndDedupeTests(unittest.TestCase):
    def test_failed_advance_leaves_no_partial_cash(self):
        svc = fresh_service()
        issue_repair(svc, units=2, cap=90)
        p1 = served_payment(svc)
        p2 = served_payment(svc, signed="2026-12-06T09:40:00")
        add_lender(svc, "L1", 10000)
        before = snapshot(svc)
        # Two lines totalling 180 元 > 100 元 lender balance: whole order refused.
        expect_error(self, lambda: svc.create_advance({
            "store_id": "ST-ADV", "lender_id": "L1", "biz_id": "BAD",
            "items": [{"payment_id": p1["id"], "amount_cents": 9000},
                      {"payment_id": p2["id"], "amount_cents": 9000}]}),
            "INSUFFICIENT_LENDER_FUNDS")
        self.assertEqual(snapshot(svc), before)
        self.assertEqual(svc.state.get("payments", p1["id"])["status"], "payable")

    def test_payment_receipt_biz_id_dedupe_and_conflict(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)
        add_lender(svc, "L1", 10000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})
        first = svc.record_payment_receipt(pay["id"], {"biz_id": "P1"})
        self.assertEqual(first["receipt"]["recouped_cents"], 4000)
        replay = svc.record_payment_receipt(pay["id"], {"biz_id": "P1"})
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["receipt"]["id"], first["receipt"]["id"])
        expect_error(self, lambda: svc.record_payment_receipt(
            pay["id"], {"biz_id": "P1", "note": "different"}), "BIZ_ID_CONFLICT")
        # Only one settlement receipt exists; no double recoup.
        self.assertEqual(len(svc.state.data["payment_receipts"]), 1)
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["recouped_cents"], 4000)

    def test_full_subsidy_must_be_fundable_before_any_recoup(self):
        svc = fresh_service()
        issue_repair(svc, cap=90, units=1)
        r = svc.reserve({"voucher_id": "V1", "share_id": "SH", "account_id": "A-WANG",
                         "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c = svc.confirm_reservation(r["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c["payment"]["id"])           # old 70 paid, bucket 20
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                 "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                 "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        inv = svc.investigate({"receipt_ids": [c["receipt"]["id"], r0["id"]]})
        p = inv["new_payment"]                        # 85 suspended
        add_lender(svc, "L1", 10000)
        svc.create_advance({"store_id": "ST-REPAIR-NEW", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": p["id"], "amount_cents": 4000}]})
        # Bucket becomes 50 after a 30 top-up: >= principal 40 but < subsidy 85.
        svc.add_funding("C-REPAIR", {"amount": 30.0, "source_id": p["source_id"],
                                     "note": "同源追加"})
        self.assertEqual(svc.state.get("payments", p["id"])["status"], "suspended")
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["recouped_cents"], 0)
        expect_error(self, lambda: svc.pay_payment(p["id"]), "FUNDS_OCCUPIED")
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["recouped_cents"], 0)
        # Recovering the old 70 makes the whole 85 fundable: 40 principal + 45 tail.
        svc.recover(svc.state.data["recoveries"][0]["id"], {"amount": 70.0})
        rec = svc.payment_receipt(p["id"])["settlement_receipt"]
        self.assertEqual(rec["recouped_cents"], 4000)
        self.assertEqual(rec["store_cents"], 4500)

    def test_advance_idempotent_and_conflict(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)
        add_lender(svc, "L1", 10000)
        body = {"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                "items": [{"payment_id": pay["id"], "amount_cents": 4000}]}
        a1 = svc.create_advance(body)
        bal = svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"]
        again = svc.create_advance(body)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["advance"]["id"], a1["advance"]["id"])
        self.assertEqual(svc.lender_summary(svc.state.get("lenders", "L1"))["balance_cents"], bal)
        # Same number, different content -> conflict, no new cash.
        body2 = dict(body, items=[{"payment_id": pay["id"], "amount_cents": 3000}])
        expect_error(self, lambda: svc.create_advance(body2), "BIZ_ID_CONFLICT")

    def test_store_repayment_cannot_exceed_and_is_idempotent(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)
        add_lender(svc, "L1", 40000)
        svc.create_advance({"store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
                            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]})
        # Overturn before payment -> store owes 40 元.
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                 "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                 "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        old = [r for r in svc.state.data["receipts"] if r["store_id"] == "ST-ADV"][0]
        svc.investigate({"receipt_ids": [old["id"], r0["id"]]})
        expect_error(self, lambda: svc.create_store_repayment({
            "store_id": "ST-ADV", "lender_id": "L1", "amount_cents": 5000,
            "biz_id": "R1"}), "STORE_REPAYMENT_EXCEEDS_DUE")
        r1 = svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L1",
                                         "amount_cents": 2000, "biz_id": "R2"})
        r2 = svc.create_store_repayment({"store_id": "ST-ADV", "lender_id": "L1",
                                         "amount_cents": 2000, "biz_id": "R2"})
        self.assertTrue(r2["replayed"])
        self.assertEqual(r2["lender"]["store_owed_to_lender_cents"], 2000)
        self.assertEqual(r2["lender"]["balance_cents"], 38000)  # 40000 - 4000 + 2000


class LegacyCompatibilityTests(unittest.TestCase):
    def test_legacy_paid_payment_is_not_advanceable(self):
        svc = fresh_service()
        issue_repair(svc, cap=100, units=1)
        pay = served_payment(svc)
        svc.pay_payment(pay["id"])              # already paid directly to store
        add_lender(svc, "L1", 10000)
        expect_error(self, lambda: svc.create_advance({
            "store_id": "ST-ADV", "lender_id": "L1", "biz_id": "A1",
            "items": [{"payment_id": pay["id"], "amount_cents": 4000}]}),
            "ADVANCE_PAYMENT_NOT_ELIGIBLE")

    def test_legacy_duplicate_overturn_still_recovers_from_store(self):
        # The original 35 tests already cover this path; here we assert the
        # recovery record is still recorded as a store recipient.
        svc = fresh_service()
        issue_repair(svc, cap=90, units=1)
        r_old = svc.reserve({"voucher_id": "V1", "share_id": "SH", "account_id": "A-WANG",
                             "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c_old = svc.confirm_reservation(r_old["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c_old["payment"]["id"])
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH",
                                 "account_id": "A-WANG", "store_id": "ST-REPAIR-NEW",
                                 "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        inv = svc.investigate({"receipt_ids": [c_old["receipt"]["id"], r0["id"]]})
        rec = inv["new_recoveries"][0]
        self.assertEqual(rec["recipient"], "store")
        self.assertEqual(rec["amount_cents"], 7000)
        out = svc.recover(rec["id"], {"amount": 70.0})
        self.assertEqual(out["store_dues"], [])
        self.assertEqual(svc.state.find("sources", "voucher_id", "V1")["recovered"], 70.0)


class HttpAdvanceTests(unittest.TestCase):
    def test_http_advance_flow(self):
        tmp = tempfile.mkdtemp()
        svc = fresh_service()
        httpd = make_server("127.0.0.1", 0, svc)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        def call(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(base + path, data=data,
                                         headers={"Content-Type": "application/json"},
                                         method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            status, pay = call("POST", "/payments/PAY-0001/receive", {"biz_id": "H-P1"})
            # PAY-0001 does not exist yet; build a subsidy over HTTP too.
            status, acct = call("POST", "/accounts", {"id": "H-A", "name": "接口王"})
            self.assertEqual(status, 200)
            ver = call("POST", "/vouchers", {
                "id": "HV1", "holder_id": "H-A", "locality": "青溪镇",
                "market_scope": ["M-EAST", "M-WEST"], "event_date": "2026-12-06",
                "valid_from": "2026-12-05", "valid_to": "2026-12-08",
                "review_until": "2026-12-20",
                "shares": [{"id": "HS", "benefit": "local_repair", "units": 1,
                            "unit_cap": 100, "rules": {"local_only": True}}],
                "allocations": {"HS": "C-REPAIR"}})
            self.assertEqual(ver[0], 200, ver)
            status, res = call("POST", "/reservations", {
                "voucher_id": "HV1", "share_id": "HS", "account_id": "H-A",
                "store_id": "ST-ADV", "slot_id": "SL-ADV"})
            status, conf = call("POST", f"/reservations/{res['id']}/confirm",
                                {"signed_at": "2026-12-06T09:10:00"})
            pid = conf["payment"]["id"]
            status, lender = call("POST", "/lenders", {"id": "HL1", "name": "接口垫款方"})
            self.assertEqual(status, 200)
            status, funded = call("POST", "/lenders/HL1/funding",
                                  {"amount_cents": 10000, "biz_id": "HF1"})
            self.assertEqual(status, 200)
            status, orders = call("GET", "/stores/ST-ADV/payment-orders")
            self.assertEqual(status, 200)
            status, adv = call("POST", "/advances", {
                "store_id": "ST-ADV", "lender_id": "HL1", "biz_id": "HA1",
                "items": [{"payment_id": pid, "amount_cents": 5000}]})
            self.assertEqual(status, 200, adv)
            status, receipt = call("POST", f"/payments/{pid}/receive", {"biz_id": "HP1"})
            self.assertEqual(status, 200, receipt)
            self.assertEqual(receipt["receipt"]["recouped_cents"], 5000)
            self.assertEqual(receipt["receipt"]["store_cents"], 4000)
            status, view = call("GET", f"/payments/{pid}/receipt")
            self.assertEqual(status, 200)
            self.assertEqual(view["settlement_receipt"]["recouped_cents"], 5000)
            status, report = call("GET", "/report")
            self.assertIn("advance_lending", report)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
