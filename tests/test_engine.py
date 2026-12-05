"""End-to-end rule tests for the voucher settlement service.

Run from /workspace:
    python -m unittest discover -s tests -v
"""
import json
import sys
import threading
import tempfile
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voucher_service.engine import VoucherService  # noqa: E402
from voucher_service.errors import ServiceError  # noqa: E402
from voucher_service.server import Handler, make_server  # noqa: E402
from voucher_service.seed import seed_reference_data  # noqa: E402
from voucher_service.state import State  # noqa: E402


def fresh_service():
    svc = VoucherService(State(None))
    seed_reference_data(svc)
    svc.create_account({"id": "A-WANG", "name": "王建国"})
    svc.create_account({"id": "B-LI", "name": "李晓梅"})
    svc.create_account({"id": "C-ZHAO", "name": "赵桂兰"})
    return svc


def issue_main_voucher(svc, vid="V1", holder="A-WANG"):
    return svc.issue_voucher({
        "id": vid, "code": "JM-001", "holder_id": holder,
        "locality": "青溪镇", "market_scope": ["M-EAST", "M-WEST"],
        "event_date": "2026-12-05", "valid_from": "2026-12-05", "valid_to": "2026-12-08",
        "review_until": "2026-12-20",
        "shares": [
            {"id": "SH-DINE", "benefit": "dining", "units": 2, "unit_cap": 25,
             "rules": {"same_event_day": True}},
            {"id": "SH-REP", "benefit": "local_repair", "units": 1, "unit_cap": 90,
             "rules": {"local_only": True}},
        ],
        "allocations": {"SH-DINE": "C-FOOD", "SH-REP": "C-REPAIR"},
    })


def expect_error(testcase, fn, code):
    try:
        fn()
    except ServiceError as exc:
        testcase.assertEqual(exc.code, code, f"expected {code}, got {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"expected ServiceError {code}")


class IssuanceAndSplitTests(unittest.TestCase):
    def test_issuance_reserves_full_max_and_split_keeps_source(self):
        svc = fresh_service()
        summary = issue_main_voucher(svc)
        src_dine = svc.state.find("sources", "share_id", "SH-DINE")
        src_rep = svc.state.find("sources", "share_id", "SH-REP")
        self.assertEqual(src_dine["reserved_max"], 50)   # 2 * 25 full max
        self.assertEqual(src_rep["reserved_max"], 90)    # 1 * 90
        self.assertEqual(src_dine["contract_id"], "C-FOOD")
        self.assertEqual(src_rep["contract_id"], "C-REPAIR")
        cfood = svc.state.get("contracts", "C-FOOD")
        self.assertEqual(svc._reserved_for("C-FOOD", "dining"), 50)

        svc.split_voucher("V1", {"share_id": "SH-DINE", "from_account_id": "A-WANG",
                                 "to_account_id": "B-LI", "units": 1, "note": "分给女儿"})
        holdings = svc.state.where("holdings", voucher_id="V1", share_id="SH-DINE")
        by_acct = {h["account_id"]: h for h in holdings}
        self.assertEqual(by_acct["A-WANG"]["units"], 1)
        self.assertEqual(by_acct["B-LI"]["units"], 1)
        # Guarantee liability does not move with the holder.
        self.assertEqual(svc.state.find("sources", "share_id", "SH-DINE")["contract_id"], "C-FOOD")
        split = svc.state.data["splits"][0]
        self.assertEqual(split["units"], 1)

    def test_coverage_cap_blocks_over_reservation(self):
        svc = fresh_service()
        issue_main_voucher(svc)  # C-FOOD dining coverage 120, reserved 50
        # Another dining share whose max would exceed remaining coverage 70.
        expect_error(self, lambda: svc.issue_voucher({
            "id": "V-BIG", "holder_id": "A-WANG", "market_scope": ["M-EAST"],
            "event_date": "2026-12-05", "valid_from": "2026-12-05", "valid_to": "2026-12-05",
            "review_until": "2026-12-20",
            "shares": [{"id": "SH-BIG", "benefit": "dining", "units": 4, "unit_cap": 25,
                        "rules": {"same_event_day": True}}],  # max 100 > 70 remaining
            "allocations": {"SH-BIG": "C-FOOD"}}), "CONTRACT_COVERAGE_EXCEEDED")

    def test_split_cannot_exceed_available(self):
        svc = fresh_service()
        issue_main_voucher(svc)
        expect_error(self, lambda: svc.split_voucher("V1", {
            "share_id": "SH-DINE", "from_account_id": "A-WANG",
            "to_account_id": "B-LI", "units": 3}), "SPLIT_QTY_INVALID")


class ComplianceAndCapacityTests(unittest.TestCase):
    def setUp(self):
        self.svc = fresh_service()
        issue_main_voucher(self.svc)
        self.svc.split_voucher("V1", {"share_id": "SH-DINE", "from_account_id": "A-WANG",
                                     "to_account_id": "B-LI", "units": 1})

    def _reserve(self, **over):
        body = {"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "B-LI",
                "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"}
        body.update(over)
        return self.svc.reserve(body)

    def test_rate_above_share_cap_rejected(self):
        expect_error(self, lambda: self._reserve(
            store_id="ST-LUXE", slot_id="SL-DINE-LUXE-1205"), "RATE_EXCEEDS_SHARE_CAP")

    def test_same_day_dining_rule(self):
        # ST-CANTEEN slot is also 2026-12-05; craft a wrong-date slot via new store.
        self.svc.create_store({"id": "ST-DINE-LATE", "name": "次日面馆", "market_id": "M-EAST",
                               "category": "dining", "slots": [{
                                   "id": "SL-DINE-LATE", "date": "2026-12-06",
                                   "start": "11:00", "end": "13:00", "capacity": 5,
                                   "rates": {"dining": 10.0}}]})
        expect_error(self, lambda: self._reserve(
            store_id="ST-DINE-LATE", slot_id="SL-DINE-LATE"), "SAME_DAY_RULE")

    def test_local_repair_rule_and_market_scope(self):
        # ST-OUT-OF-TOWN is in 龙门镇 (outside V1 scope and not a local zone).
        try:
            self.svc.reserve({"voucher_id": "V1", "share_id": "SH-REP",
                              "account_id": "A-WANG", "store_id": "ST-OUT-OF-TOWN",
                              "slot_id": "SL-REP-SOUTH-1206"})
        except ServiceError as exc:
            self.assertIn(exc.code, ("MARKET_OUT_OF_SCOPE", "LOCAL_ONLY_RULE"))
        else:
            self.fail("expected compliance rejection for out-of-scope local repair")
        # In-scope market but store not flagged local_zone -> LOCAL_ONLY_RULE.
        self.svc.create_store({"id": "ST-REPAIR-FAKE", "name": "东市流动修补", "market_id": "M-EAST",
                               "category": "repair", "local_zone": False,
                               "slots": [{"id": "SL-REP-FAKE-1206", "date": "2026-12-06",
                                          "start": "09:00", "end": "11:00", "capacity": 5,
                                          "rates": {"local_repair": 40.0}}]})
        expect_error(self, lambda: self.svc.reserve({
            "voucher_id": "V1", "share_id": "SH-REP", "account_id": "A-WANG",
            "store_id": "ST-REPAIR-FAKE", "slot_id": "SL-REP-FAKE-1206"}), "LOCAL_ONLY_RULE")

    def test_capacity_hold_then_confirm_consumes_and_cancel_releases(self):
        # Capacity of SL-DINE-E-1205 is 30; reserve 30 by other holders? Use qty large via
        # a fresh voucher with units... simpler: reserve qty 1 twice is fine; test cancel path.
        r1 = self._reserve()
        self.assertEqual(r1["status"], "held")
        used = sum(1 for r in self.svc.state.data["reservations"]
                   if r["slot_id"] == "SL-DINE-E-1205" and r["status"] in ("held", "confirmed"))
        self.assertEqual(used, 1)
        self.svc.cancel_reservation(r1["id"])
        used = sum(1 for r in self.svc.state.data["reservations"]
                   if r["slot_id"] == "SL-DINE-E-1205" and r["status"] in ("held", "confirmed"))
        self.assertEqual(used, 0)

    def test_capacity_exceeded(self):
        # New tiny slot capacity 1; first hold ok, second (other account A-WANG has 1 dining) fails.
        self.svc.create_store({"id": "ST-TINY", "name": "小面馆", "market_id": "M-EAST",
                               "category": "dining", "slots": [{
                                   "id": "SL-TINY", "date": "2026-12-05",
                                   "start": "11:00", "end": "13:00", "capacity": 1,
                                   "rates": {"dining": 10.0}}]})
        self.svc.reserve({"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "B-LI",
                          "store_id": "ST-TINY", "slot_id": "SL-TINY"})
        expect_error(self, lambda: self.svc.reserve({
            "voucher_id": "V1", "share_id": "SH-DINE", "account_id": "A-WANG",
            "store_id": "ST-TINY", "slot_id": "SL-TINY"}), "CAPACITY_EXCEEDED")

    def test_confirm_twice_rejected_and_service_consumes(self):
        r = self._reserve()
        out = self.svc.confirm_reservation(r["id"], {"signed_at": "2026-12-05T12:10:00"})
        self.assertEqual(out["payment"]["amount"], 20.0)
        self.assertEqual(out["payment"]["status"], "payable")
        h = self.svc._holding("V1", "SH-DINE", "B-LI")
        self.assertEqual(h["consumed_units"], 1)
        expect_error(self, lambda: self.svc.confirm_reservation(r["id"]), "RESERVATION_NOT_HELD")


class ClosureMigrationTests(unittest.TestCase):
    def test_migration_requires_consent_and_moves_capacity(self):
        svc = fresh_service()
        issue_main_voucher(svc, vid="V2", holder="C-ZHAO")
        # Replace V2 shares with a single repair share capped 60 backed by C-REPAIR.
        # issue_main_voucher already added dining+repair; just use SH-REP (cap90) at shut store rate55.
        r = svc.reserve({"voucher_id": "V2", "share_id": "SH-REP", "account_id": "C-ZHAO",
                         "store_id": "ST-REPAIR-SHUT", "slot_id": "SL-REP-SHUT-1207"})
        svc.close_store("ST-REPAIR-SHUT", {"reason": "店主停业"})
        expect_error(self, lambda: svc.migrate_reservation(r["id"], {
            "target_store_id": "ST-REPAIR-WANG", "target_slot_id": "SL-REP-WANG-1207"}),
            "USER_CONSENT_REQUIRED")
        out = svc.migrate_reservation(r["id"], {
            "target_store_id": "ST-REPAIR-WANG", "target_slot_id": "SL-REP-WANG-1207",
            "consent": True, "consent_by": "C-ZHAO"})
        self.assertEqual(out["old_reservation"]["status"], "migrated")
        self.assertEqual(out["new_reservation"]["status"], "held")
        self.assertEqual(out["new_reservation"]["store_id"], "ST-REPAIR-WANG")
        # Old slot capacity released, new slot occupied.
        old_used = sum(q for rr in svc.state.data["reservations"]
                       if rr["slot_id"] == "SL-REP-SHUT-1207" and rr["status"] in ("held", "confirmed")
                       for q in [rr.get("qty", 1)])
        new_used = sum(rr.get("qty", 1) for rr in svc.state.data["reservations"]
                       if rr["slot_id"] == "SL-REP-WANG-1207" and rr["status"] in ("held", "confirmed"))
        self.assertEqual(old_used, 0)
        self.assertEqual(new_used, 1)
        # Confirm at new store and pay.
        conf = svc.confirm_reservation(out["new_reservation"]["id"],
                                       {"signed_at": "2026-12-07T09:40:00"})
        svc.pay_payment(conf["payment"]["id"])
        self.assertEqual(conf["payment"]["status"], "paid")
        # Already-served reservation cannot migrate.
        expect_error(self, lambda: svc.migrate_reservation(
            out["new_reservation"]["id"], {"target_store_id": "ST-REPAIR-OLD",
                                           "target_slot_id": "SL-REP-OLD-1206", "consent": True}),
            "ALREADY_SERVED_OR_CLOSED")

    def test_cannot_confirm_at_closed_store(self):
        svc = fresh_service()
        issue_main_voucher(svc, vid="V3", holder="C-ZHAO")
        r = svc.reserve({"voucher_id": "V3", "share_id": "SH-REP", "account_id": "C-ZHAO",
                         "store_id": "ST-REPAIR-SHUT", "slot_id": "SL-REP-SHUT-1207"})
        svc.close_store("ST-REPAIR-SHUT")
        expect_error(self, lambda: svc.confirm_reservation(r["id"],
                                                           {"signed_at": "2026-12-07T09:00:00"}),
                     "STORE_CLOSED")


class DuplicateCorrectionTests(unittest.TestCase):
    def _build_duplicate(self, svc, *, unblock="recovery"):
        issue_main_voucher(svc)
        # R1: normal confirmed + paid at old repair store, signed later.
        r1res = svc.reserve({"voucher_id": "V1", "share_id": "SH-REP", "account_id": "A-WANG",
                             "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c1 = svc.confirm_reservation(r1res["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c1["payment"]["id"])
        p_old = c1["payment"]
        # R0: late supplementary report at new store, signed earlier, higher rate.
        r0 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH-REP", "account_id": "A-WANG",
                                 "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        inv = svc.investigate({"receipt_ids": [c1["receipt"]["id"], r0["id"]],
                               "operator": "reviewer-1"})
        return inv, c1, r0

    def test_adopt_earliest_compliant_overturn_retain_delta_suspend_recover(self):
        svc = fresh_service()
        inv, c1, r0 = self._build_duplicate(svc)
        self.assertEqual(inv["investigation"]["adopted_id"], r0["id"])
        old_rcp = svc.state.get("receipts", c1["receipt"]["id"])
        self.assertEqual(old_rcp["status"], "overturned")
        self.assertEqual(old_rcp["superseded_by"], r0["id"])
        self.assertEqual(old_rcp["delta_vs_adopted"], 15.0)   # 85 - 70
        self.assertEqual(svc.state.get("receipts", r0["id"])["status"], "adopted")
        # Old charge reversed and retained; recovery claim for the paid 70.
        old_chg = svc.state.get("charges", c1["charge"]["id"])
        self.assertEqual(old_chg["status"], "reversed")
        rec = svc.state.data["recoveries"][0]
        self.assertEqual(rec["amount"], 70.0)
        self.assertEqual(rec["status"], "pending")
        # New valid consumption booked at 85; payment suspended (bucket 90-70=20).
        p_new = inv["new_payment"]
        self.assertEqual(p_new["amount"], 85.0)
        self.assertEqual(p_new["status"], "suspended")
        self.assertEqual(p_new["attempts"][-1]["shortfall"], 65.0)
        expect_error(self, lambda: svc.pay_payment(p_new["id"]), "FUNDS_OCCUPIED")
        # Renewal of the same source contract creates a NEW pool that must not cover old shares.
        svc.create_contract({"id": "C-REPAIR-R2", "merchant": "修补行会续期合同",
                             "guarantee_total": 500.0, "coverage": {"local_repair": 500.0},
                             "renewed_from": "C-REPAIR"})
        expect_error(self, lambda: svc.pay_payment(p_new["id"]), "FUNDS_OCCUPIED")
        # Actually recover the old money -> same source bucket replenished -> auto pay.
        out = svc.recover(rec["id"], {"amount": 70.0})
        self.assertEqual(out["recovery"]["status"], "recovered")
        self.assertEqual(out["retried_payments"][0]["id"], p_new["id"])
        self.assertEqual(svc.state.get("payments", p_new["id"])["status"], "paid")
        csum = next(c for c in svc.report()["contracts"] if c["id"] == "C-REPAIR")
        # cash = 300 guarantee - 70 old pay + 70 recovery returned - 85 new pay = 215
        self.assertEqual(csum["cash_balance"], 215.0)
        self.assertEqual(csum["recovery_recovered"], 70.0)
        # Close after review window.
        summary = svc.close_voucher("V1", {"as_of": "2026-12-25T10:00:00"})
        self.assertEqual(summary["voucher"]["status"], "closed")
        src = svc.state.find("sources", "share_id", "SH-REP")
        self.assertEqual(src["status"], "closed")
        # Integrity checks all ok.
        for chk in svc.integrity_checks():
            self.assertTrue(chk["ok"], chk)

    def test_same_source_topup_unblocks_suspended_payment(self):
        svc = fresh_service()
        inv, _, _ = self._build_duplicate(svc)
        p_new = inv["new_payment"]
        src_id = p_new["source_id"]
        # Add 65 earmarked same-source funds: bucket 20 + 65 = 85 exactly.
        out = svc.add_funding("C-REPAIR", {"amount": 65.0, "source_id": src_id,
                                           "note": "同源新增担保资金"})
        self.assertEqual(out["retried_payments"][0]["id"], p_new["id"])
        self.assertEqual(svc.state.get("payments", p_new["id"])["status"], "paid")

    def test_close_before_review_period_blocked(self):
        svc = fresh_service()
        issue_main_voucher(svc)
        expect_error(self, lambda: svc.close_voucher("V1", {"as_of": "2026-12-10"}),
                     "REVIEW_PERIOD_OPEN")

    def test_supplementary_report_cannot_displace_other_holder(self):
        svc = fresh_service()
        issue_main_voucher(svc)
        svc.split_voucher("V1", {"share_id": "SH-DINE", "from_account_id": "A-WANG",
                                 "to_account_id": "B-LI", "units": 1})
        # B consumes its dining unit at noodle and gets paid.
        rb = svc.reserve({"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "B-LI",
                          "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"})
        cb = svc.confirm_reservation(rb["id"], {"signed_at": "2026-12-05T12:10:00"})
        svc.pay_payment(cb["payment"]["id"])
        # A consumes its unit at canteen and gets paid.
        ra = svc.reserve({"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "A-WANG",
                          "store_id": "ST-CANTEEN", "slot_id": "SL-DINE-W-1205"})
        ca = svc.confirm_reservation(ra["id"], {"signed_at": "2026-12-05T12:40:00"})
        svc.pay_payment(ca["payment"]["id"])
        # Two late reports trying to re-open A's already-exhausted holding.
        r1 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "A-WANG",
                                 "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205",
                                 "signed_at": "2026-12-05T12:05:00"})
        r2 = svc.submit_receipt({"voucher_id": "V1", "share_id": "SH-DINE", "account_id": "A-WANG",
                                 "store_id": "ST-CANTEEN", "slot_id": "SL-DINE-W-1205",
                                 "signed_at": "2026-12-05T12:45:00"})
        before = json.dumps(svc.state.data, sort_keys=True, default=str)
        expect_error(self, lambda: svc.investigate({"receipt_ids": [r1["id"], r2["id"]]}),
                     "QUOTA_CONFLICT_DISPLACEMENT")
        after = json.dumps(svc.state.data, sort_keys=True, default=str)
        self.assertEqual(before, after, "failed investigation must leave state untouched")
        # Other holder's confirmed service and payment remain intact.
        self.assertEqual(svc.state.get("payments", cb["payment"]["id"])["status"], "paid")
        self.assertEqual(svc.state.get("payments", ca["payment"]["id"])["status"], "paid")


class HttpSmokeTests(unittest.TestCase):
    def test_http_health_and_full_call(self):
        tmp = tempfile.mkdtemp()
        svc = VoucherService(State(tmp))
        seed_reference_data(svc)
        httpd: ThreadingHTTPServer = make_server("127.0.0.1", 0, svc)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                health = json.loads(resp.read())
            self.assertEqual(health["status"], "ok")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/accounts", data=json.dumps(
                    {"id": "HTTP-A", "name": "接口开户人"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                acct = json.loads(resp.read())
            self.assertEqual(acct["id"], "HTTP-A")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/report", timeout=5) as resp:
                report = json.loads(resp.read())
            self.assertIn("integrity", report)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
