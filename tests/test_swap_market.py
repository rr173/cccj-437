"""Tests for the cashless mutual-aid swap marketplace.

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
from voucher_service.state import State, now_iso  # noqa: E402


def fresh_service(data_dir=None):
    svc = VoucherService(State(data_dir))
    seed_reference_data(svc)
    svc.create_contract({"id": "C-BIG", "merchant": "互换演示联合担保",
                         "guarantee_total": 5000.0,
                         "coverage": {"dining": 5000.0, "local_repair": 5000.0}})
    return svc


def ensure_account(svc, aid):
    if not svc.state.find("accounts", "id", aid):
        svc.create_account({"id": aid, "name": aid})
    return aid


def issue_unit(svc, vid, holder, benefit="dining", units=1, cap=10, contract="C-BIG", sid="SD"):
    ensure_account(svc, holder)
    return svc.issue_voucher({
        "id": vid, "holder_id": holder, "locality": "青溪镇",
        "market_scope": ["M-EAST", "M-WEST"],
        "event_date": "2026-12-05", "valid_from": "2026-12-05", "valid_to": "2026-12-08",
        "review_until": "2026-12-20",
        "shares": [{"id": sid, "benefit": benefit, "units": units, "unit_cap": cap,
                    "rules": {}}],
        "allocations": {sid: contract},
    })


def item(vid, qty=1, share="SD"):
    return {"voucher_id": vid, "share_id": share, "qty": qty}


def expect_error(testcase, fn, code):
    try:
        fn()
    except ServiceError as exc:
        testcase.assertEqual(exc.code, code, f"expected {code}, got {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"expected ServiceError {code}")


def holding_units(svc, vid, share, account):
    rows = svc.state.where("holdings", voucher_id=vid, share_id=share, account_id=account)
    return rows[0]["units"] if rows else 0


def give_voucher(svc, aid, vid, benefit="dining", cap=10, sid="SD"):
    issue_unit(svc, vid, aid, benefit=benefit, cap=cap, sid=sid)


class CycleMatchingTests(unittest.TestCase):
    def test_three_way_cycle_whole_groups(self):
        svc = fresh_service()
        for aid, vid in [("A", "VA"), ("B", "VB"), ("C", "VC")]:
            give_voucher(svc, aid, vid)
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [item("VB")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VC")]})
        svc.create_mandate({"id": "M-C", "account_id": "C", "give": [item("VC")],
                            "accept": [item("VA")]})
        out = svc.run_match({"id": "MAT-1", "mandate_ids": ["M-A", "M-B", "M-C"]})
        self.assertEqual(out["households"], 3)
        self.assertEqual(out["selected_mandate_ids"], ["M-A", "M-B", "M-C"])
        self.assertEqual(len(out["cycles"]), 1)
        self.assertEqual(len(out["cycles"][0]["account_ids"]), 3)
        # Every household ends up holding the voucher its accepted group named.
        self.assertEqual(holding_units(svc, "VA", "SD", "C"), 1)
        self.assertEqual(holding_units(svc, "VB", "SD", "A"), 1)
        self.assertEqual(holding_units(svc, "VC", "SD", "B"), 1)
        for aid, vid in [("A", "VA"), ("B", "VB"), ("C", "VC")]:
            self.assertEqual(holding_units(svc, vid, "SD", aid), 0)
        for mid in ("M-A", "M-B", "M-C"):
            self.assertEqual(svc.state.get("mandates", mid)["status"], "matched")
        # Swaps move holdings only -- no charge / payment rows are produced.
        self.assertEqual(svc.state.data["charges"], [])
        self.assertEqual(svc.state.data["payments"], [])
        self.assertEqual(out["status"], "settled")

    def test_multi_item_group_is_swapped_whole(self):
        svc = fresh_service()
        give_voucher(svc, "A", "VA-DINE")
        issue_unit(svc, "VA-REP", "A", benefit="local_repair", cap=30, sid="SR")
        give_voucher(svc, "B", "VB")
        # A hands over a two-line group; B accepts exactly that group.
        svc.create_mandate({"id": "M-A", "account_id": "A",
                            "give": [item("VA-DINE"), item("VA-REP", share="SR")],
                            "accept": [item("VB")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VA-DINE"), item("VA-REP", share="SR")]})
        out = svc.run_match({"id": "MAT-2", "mandate_ids": ["M-A", "M-B"]})
        self.assertEqual(out["households"], 2)
        self.assertEqual(holding_units(svc, "VA-REP", "SR", "B"), 1)
        self.assertEqual(holding_units(svc, "VA-DINE", "SD", "B"), 1)
        self.assertEqual(holding_units(svc, "VB", "SD", "A"), 1)

    def test_greedy_two_way_would_lose_household_count(self):
        svc = fresh_service()
        for aid, vid in [("A", "VA"), ("B", "VB"), ("C", "VC")]:
            give_voucher(svc, aid, vid)
        # Give B a second voucher so it can file an alternative delegation.
        give_voucher(svc, "B", "VB2")
        # Legal cycles:
        #   2-cycle {VA, VB}:  VA -> B (accepts VA), VB -> A (accepts VB)   2 households
        #   3-cycle {VA, VC, VB2}: VA -> C, VC -> B2, VB2 -> A              3 households
        # A mandate may participate in both.  Greedy largest-first could pick the
        # 3-cycle directly here, so instead greedily picking the "smallest cycle
        # first" would take the 2-cycle and lose a household; the optimum is 3.
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [[item("VB")], [item("VB2")]]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VA")]})
        svc.create_mandate({"id": "M-C", "account_id": "C", "give": [item("VC")],
                            "accept": [item("VA")]})
        svc.create_mandate({"id": "M-B2", "account_id": "B", "give": [item("VB2")],
                            "accept": [item("VC")]})
        out = svc.run_match({"id": "MAT-3",
                             "mandate_ids": ["M-A", "M-B", "M-C", "M-B2"]})
        self.assertEqual(out["households"], 3)
        self.assertEqual(out["selected_mandate_ids"], ["M-A", "M-B2", "M-C"])

    def test_tie_break_lexicographically_smallest_mandate_list(self):
        svc = fresh_service()
        for aid, vid in [("A", "VA"), ("B", "VB"), ("C", "VC")]:
            give_voucher(svc, aid, vid)
        # Two *conflicting* 2-cycles share A's mandate, so only one can run and
        # both give a household count of 2: {M-1, M-2} (A<->B) or {M-1, M-3} (A<->C).
        # The lexicographically smallest matching mandate list is ["M-1", "M-2"].
        svc.create_mandate({"id": "M-1", "account_id": "A", "give": [item("VA")],
                            "accept": [[item("VB")], [item("VC")]]})
        svc.create_mandate({"id": "M-2", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VA")]})
        svc.create_mandate({"id": "M-3", "account_id": "C", "give": [item("VC")],
                            "accept": [item("VA")]})
        out = svc.run_match({"id": "MAT-4", "mandate_ids": ["M-1", "M-2", "M-3"]})
        self.assertEqual(out["households"], 2)
        self.assertEqual(out["selected_mandate_ids"], ["M-1", "M-2"])
        # A received VB (the M-2 partner), not VC.
        self.assertEqual(holding_units(svc, "VB", "SD", "A"), 1)
        self.assertEqual(holding_units(svc, "VC", "SD", "A"), 0)

    def test_one_household_matches_at_most_one_mandate(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=2)
        give_voucher(svc, "B", "VB")
        give_voucher(svc, "C", "VC")
        # A files two mandates on its two separate units.
        svc.create_mandate({"id": "M-A1", "account_id": "A",
                            "give": [item("VA")], "accept": [item("VB")]})
        svc.create_mandate({"id": "M-A2", "account_id": "A",
                            "give": [item("VA")], "accept": [item("VC")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VA")]})
        svc.create_mandate({"id": "M-C", "account_id": "C", "give": [item("VC")],
                            "accept": [item("VA")]})
        # Only one of A's mandates can be part of any legal solution, so the best
        # household count is 2 (A plus one partner), never 3.
        out = svc.run_match({"id": "MAT-5",
                             "mandate_ids": ["M-A1", "M-A2", "M-B", "M-C"]})
        self.assertEqual(out["households"], 2)
        chosen = [m for m in ("M-A1", "M-A2") if svc.state.get("mandates", m)["status"] == "matched"]
        self.assertEqual(len(chosen), 1)


class MandateContentionTests(unittest.TestCase):
    def test_pending_mandate_blocks_split_reserve_and_confirm(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=2)
        give_voucher(svc, "B", "VB")
        svc.create_mandate({"id": "M-A", "account_id": "A",
                            "give": [item("VA", qty=2)], "accept": [item("VB")]})
        # Ordinary split cannot carve out units promised to a pending mandate.
        expect_error(self, lambda: svc.split_voucher("VA", {
            "share_id": "SD", "from_account_id": "A", "to_account_id": "B", "units": 1}),
            "SPLIT_QTY_INVALID")
        # Booking cannot reserve them either.
        expect_error(self, lambda: svc.reserve({
            "voucher_id": "VA", "share_id": "SD", "account_id": "A",
            "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"}), "SHARE_UNITS_EXHAUSTED")

    def test_withdraw_restores_availability(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=2)
        give_voucher(svc, "B", "VB")
        m = svc.create_mandate({"id": "M-A", "account_id": "A",
                                "give": [item("VA", qty=2)], "accept": [item("VB")]})
        self.assertEqual(svc._disposable_units("VA", "SD", "A"), 0)
        svc.withdraw_mandate("M-A")
        self.assertEqual(svc._disposable_units("VA", "SD", "A"), 2)
        # Withdrawal restores ordinary operations.
        svc.split_voucher("VA", {"share_id": "SD", "from_account_id": "A",
                                 "to_account_id": "B", "units": 1})
        # Cannot withdraw after a match was settled.
        expect_error(self, lambda: svc.withdraw_mandate("M-A"), "MANDATE_NOT_PENDING")

    def test_held_reservation_and_mandate_share_disposable_balance(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=2, cap=20)
        give_voucher(svc, "B", "VB")
        # A books one unit (held) -> 1 disposable.
        res = svc.reserve({"voucher_id": "VA", "share_id": "SD", "account_id": "A",
                           "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"})
        self.assertEqual(svc._disposable_units("VA", "SD", "A"), 1)
        # Mandate for the remaining unit is accepted.
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [item("VB")]})
        self.assertEqual(svc._disposable_units("VA", "SD", "A"), 0)
        # The held reservation can still be confirmed (it owns its own unit).
        conf = svc.confirm_reservation(res["id"], {"signed_at": "2026-12-05T12:10:00"})
        self.assertEqual(conf["payment"]["amount"], 20.0)
        # A second booking is now impossible.
        expect_error(self, lambda: svc.reserve({
            "voucher_id": "VA", "share_id": "SD", "account_id": "A",
            "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"}), "SHARE_UNITS_EXHAUSTED")

    def test_mandate_rejects_unowned_or_consumed_shares(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=1, cap=25)
        issue_unit(svc, "VB", "B", units=1, cap=25)
        ensure_account(svc, "B")  # real account that simply owns nothing on VA
        # B owns nothing on VA.
        expect_error(self, lambda: svc.create_mandate({
            "id": "M-B", "account_id": "B", "give": [item("VA")], "accept": [item("VB")]}),
            "INSUFFICIENT_DISPOSABLE")
        # Consume A's only unit, then delegating it fails.
        r = svc.reserve({"voucher_id": "VA", "share_id": "SD", "account_id": "A",
                         "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"})
        svc.confirm_reservation(r["id"], {"signed_at": "2026-12-05T12:10:00"})
        expect_error(self, lambda: svc.create_mandate({
            "id": "M-A", "account_id": "A", "give": [item("VA")], "accept": [item("VB")]}),
            "INSUFFICIENT_DISPOSABLE")


class SessionValidationTests(unittest.TestCase):
    def _base(self):
        svc = fresh_service()
        for aid, vid in [("A", "VA"), ("B", "VB")]:
            give_voucher(svc, aid, vid)
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [item("VB")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VA")]})
        return svc

    def test_unknown_id_errors_and_terminal_are_skipped(self):
        svc = self._base()
        expect_error(self, lambda: svc.run_match(
            {"id": "MAT-X", "mandate_ids": ["M-A", "NOPE"]}), "NOT_FOUND")
        svc.withdraw_mandate("M-A")
        out = svc.run_match({"id": "MAT-1", "mandate_ids": ["M-A", "M-B"]})
        self.assertEqual(out["households"], 0)
        self.assertEqual([s["id"] for s in out["skipped_ids"]], ["M-A"])
        self.assertEqual(svc.state.get("mandates", "M-B")["status"], "pending")

    def test_more_than_twenty_rejected(self):
        svc = fresh_service()
        ids = []
        for i in range(21):
            aid = f"H{i}"
            vid = f"V{i}"
            give_voucher(svc, aid, vid)
            svc.create_mandate({"id": f"M{i}", "account_id": aid,
                                "give": [item(vid)], "accept": [item("V0")]})
            ids.append(f"M{i}")
        expect_error(self, lambda: svc.run_match({"id": "MAT-21", "mandate_ids": ids}),
                     "TOO_MANY_MANDATES")

    def test_repeat_session_returns_previous_result_and_conflict(self):
        svc = self._base()
        first = svc.run_match({"id": "MAT-1", "mandate_ids": ["M-A", "M-B"]})
        again = svc.run_match({"id": "MAT-1", "mandate_ids": ["M-B", "M-A"]})
        self.assertEqual(first, again)
        self.assertEqual(len(svc.state.data["matches"]), 1)
        # Same id, different mandate set -> conflict; the swap must not repeat.
        expect_error(self, lambda: svc.run_match(
            {"id": "MAT-1", "mandate_ids": ["M-A"]}), "MATCH_ID_CONFLICT")


class ServicePriorityTests(unittest.TestCase):
    def _duplicate_universe(self):
        svc = fresh_service()
        # A holds two repair units so it can delegate then still be hit by a
        # duplicate investigation on one of them.
        issue_unit(svc, "VA", "A", benefit="local_repair", units=2, cap=90, sid="SR")
        # Normal service at old store.
        r1 = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                          "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c1 = svc.confirm_reservation(r1["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c1["payment"]["id"])
        return svc, c1

    def test_investigation_cancels_newest_pending_mandate_and_service_survives(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", benefit="local_repair", units=2, cap=90, sid="SR")
        issue_unit(svc, "VB", "B", benefit="local_repair", units=2, cap=90, sid="SR")
        # A books one unit, then delegates the remaining unit.
        r1 = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                          "store_id": "ST-REPAIR-WANG", "slot_id": "SL-REP-WANG-1207"})
        svc.create_mandate({"id": "M-OLD", "account_id": "A",
                            "give": [item("VA", share="SR")],
                            "accept": [item("VB", share="SR")]})
        # A separate pending mandate from B is unaffected.
        svc.create_mandate({"id": "M-OTHER", "account_id": "B",
                            "give": [item("VB", share="SR")],
                            "accept": [item("VA", share="SR")]})
        c1 = svc.confirm_reservation(r1["id"], {"signed_at": "2026-12-07T09:40:00"})
        svc.pay_payment(c1["payment"]["id"])
        self.assertEqual(svc._disposable_units("VA", "SR", "A"), 0)
        # Duplicate investigation adopts the earlier-signed supplementary receipt
        # for two units, overturns the one-unit booking: net consumption is now
        # two units, leaving A's one-unit delegation short.
        r0 = svc.submit_receipt({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                                 "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00", "qty": 2})
        inv = svc.investigate({"receipt_ids": [c1["receipt"]["id"], r0["id"]]})
        self.assertEqual(inv["investigation"]["adopted_id"], r0["id"])
        self.assertEqual([m["id"] for m in inv["cancelled_mandates"]], ["M-OLD"])
        self.assertEqual(svc.state.get("mandates", "M-OLD")["status"], "cancelled_insufficient")
        self.assertEqual(svc.state.get("mandates", "M-OTHER")["status"], "pending")
        self.assertEqual(svc._disposable_units("VA", "SR", "A"), 0)
        # The adopted service and its payment still exist.
        self.assertIsNotNone(inv["new_payment"])

    def test_earlier_reservation_capacity_retained_and_newest_mandate_cancelled(self):
        svc = fresh_service()
        # A owns 3 units.  Two held reservations occupy capacity; a pending
        # mandate covers the last unit.  The investigation's net consumption of
        # two units makes the delegation short; the pending hold keeps its slot.
        issue_unit(svc, "VA", "A", units=3, cap=90, benefit="local_repair", sid="SR")
        r1 = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                          "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        r2 = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                          "store_id": "ST-REPAIR-WANG", "slot_id": "SL-REP-WANG-1207"})
        give_voucher(svc, "B", "VB", benefit="local_repair", cap=90, sid="SR")
        svc.create_mandate({"id": "M-1", "account_id": "A",
                            "give": [item("VA", share="SR")],
                            "accept": [item("VB", share="SR")]})
        c1 = svc.confirm_reservation(r1["id"], {"signed_at": "2026-12-06T10:05:00"})
        svc.pay_payment(c1["payment"]["id"])
        r0 = svc.submit_receipt({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                                 "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00", "qty": 2})
        inv = svc.investigate({"receipt_ids": [c1["receipt"]["id"], r0["id"]]})
        self.assertEqual([m["id"] for m in inv["cancelled_mandates"]], ["M-1"])
        # The held reservation r2 is untouched (still held) and keeps capacity.
        self.assertEqual(svc.state.get("reservations", r2["id"])["status"], "held")

    def test_completed_swap_not_reversed_by_investigation(self):
        svc = fresh_service()
        for aid, vid in [("A", "VA"), ("B", "VB")]:
            issue_unit(svc, vid, aid, benefit="local_repair", units=2, cap=90, sid="SR")
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA", share="SR")],
                            "accept": [item("VB", share="SR")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB", share="SR")],
                            "accept": [item("VA", share="SR")]})
        out = svc.run_match({"id": "MAT", "mandate_ids": ["M-A", "M-B"]})
        self.assertEqual(out["households"], 2)
        before = holding_units(svc, "VA", "SR", "B")
        # A duplicate investigation on A's remaining share cannot roll back the swap.
        r1 = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                          "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        c1 = svc.confirm_reservation(r1["id"], {"signed_at": "2026-12-06T10:05:00"})
        r0 = svc.submit_receipt({"voucher_id": "VA", "share_id": "SR", "account_id": "A",
                                 "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
                                 "signed_at": "2026-12-06T08:40:00"})
        svc.investigate({"receipt_ids": [c1["receipt"]["id"], r0["id"]]})
        self.assertEqual(holding_units(svc, "VA", "SR", "B"), before)  # swap persisted
        self.assertEqual(svc.state.get("mandates", "M-A")["status"], "matched")


class CloseAndPersistenceTests(unittest.TestCase):
    def test_close_blocked_by_pending_mandate(self):
        svc = fresh_service()
        issue_unit(svc, "VA", "A", units=1)
        give_voucher(svc, "B", "VB")
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [{"voucher_id": "VB", "share_id": "SD", "qty": 1}]})
        err = expect_error(self, lambda: svc.close_voucher("VA", {"as_of": "2026-12-25"}),
                           "OPEN_MANDATES")
        self.assertEqual(err.details["mandate_ids"], ["M-A"])
        svc.withdraw_mandate("M-A")
        svc.close_voucher("VA", {"as_of": "2026-12-25"})
        self.assertEqual(svc.state.get("vouchers", "VA")["status"], "closed")

    def test_state_reload_keeps_pending_mandates_and_match_results(self):
        tmp = tempfile.mkdtemp()
        svc = fresh_service(tmp)
        for aid, vid in [("A", "VA"), ("B", "VB"), ("C", "VC")]:
            give_voucher(svc, aid, vid)
        svc.create_mandate({"id": "M-A", "account_id": "A", "give": [item("VA")],
                            "accept": [item("VB")]})
        svc.create_mandate({"id": "M-B", "account_id": "B", "give": [item("VB")],
                            "accept": [item("VC")]})
        svc.create_mandate({"id": "M-C", "account_id": "C", "give": [item("VC")],
                            "accept": [item("VA")]})
        out = svc.run_match({"id": "MAT-1", "mandate_ids": ["M-A", "M-B", "M-C"]})
        # An extra pending mandate survives a restart.
        issue_unit(svc, "VD", "D")
        issue_unit(svc, "VE", "E")
        svc.create_mandate({"id": "M-D", "account_id": "D", "give": [item("VD")],
                            "accept": [item("VE")]})
        svc.state.save()

        reloaded = VoucherService(State(tmp))
        self.assertEqual(reloaded.state.get("matches", "MAT-1")["exchanges"],
                         out["exchanges"])
        self.assertEqual(reloaded.state.get("mandates", "M-D")["status"], "pending")
        self.assertEqual(reloaded.state.get("mandates", "M-A")["status"], "matched")
        self.assertEqual(holding_units(reloaded, "VA", "SD", "C"), 1)


class SwapServiceSettlementTests(unittest.TestCase):
    def test_swapped_units_are_served_against_original_guarantee(self):
        svc = fresh_service()
        # Original guarantee: each dining share sits under C-BIG.
        issue_unit(svc, "VA", "A", benefit="local_repair", units=1, cap=90, sid="SR")
        give_voucher(svc, "B", "VB")
        svc.create_mandate({"id": "M-A", "account_id": "A",
                            "give": [item("VA", share="SR")], "accept": [item("VB")]})
        svc.create_mandate({"id": "M-B", "account_id": "B",
                            "give": [item("VB")], "accept": [item("VA", share="SR")]})
        svc.run_match({"id": "MAT", "mandate_ids": ["M-A", "M-B"]})
        # B now holds A's repair unit and A holds B's dining unit.
        self.assertEqual(holding_units(svc, "VA", "SR", "B"), 1)
        self.assertEqual(holding_units(svc, "VB", "SD", "A"), 1)
        # B actually services the inherited repair unit at a compliant store.
        r = svc.reserve({"voucher_id": "VA", "share_id": "SR", "account_id": "B",
                         "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
        conf = svc.confirm_reservation(r["id"], {"signed_at": "2026-12-06T09:30:00"})
        pay = svc.pay_payment(conf["payment"]["id"])
        self.assertEqual(pay["status"], "paid")
        # Payment still settles to the original guarantee contract of that share.
        src = svc.state.find("sources", "share_id", "SR")
        self.assertEqual(src["contract_id"], "C-BIG")
        self.assertEqual(conf["charge"]["contract_id"], "C-BIG")
        self.assertEqual(conf["payment"]["payee_store_id"], "ST-REPAIR-OLD")
        # The swap itself left no charge/payment of its own.
        self.assertEqual(len(svc.state.data["charges"]), 1)
        self.assertEqual(len(svc.state.data["payments"]), 1)


class SwapHttpTests(unittest.TestCase):
    def test_mandate_and_match_over_http(self):
        tmp = tempfile.mkdtemp()
        svc = fresh_service(tmp)
        for aid, vid in [("A", "VA"), ("B", "VB")]:
            issue_unit(svc, vid, aid)
        httpd = make_server("127.0.0.1", 0, svc)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        def call(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=data,
                headers={"Content-Type": "application/json"}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            s, m = call("POST", "/mandates", {
                "id": "M-A", "account_id": "A", "give": [item("VA")],
                "accept": [item("VB")]})
            self.assertEqual(s, 200, m)
            s, m = call("POST", "/mandates", {
                "id": "M-B", "account_id": "B", "give": [item("VB")],
                "accept": [item("VA")]})
            self.assertEqual(s, 200, m)
            s, out = call("POST", "/matches", {"id": "MAT-1",
                                               "mandate_ids": ["M-A", "M-B"]})
            self.assertEqual(s, 200, out)
            self.assertEqual(out["households"], 2)
            s, again = call("POST", "/matches", {"id": "MAT-1",
                                                 "mandate_ids": ["M-A", "M-B"]})
            self.assertEqual(s, 200)
            self.assertEqual(again["exchanges"], out["exchanges"])
            s, fetched = call("GET", "/matches/MAT-1")
            self.assertEqual(s, 200)
            self.assertEqual(fetched["exchanges"], out["exchanges"])
            s, ms = call("GET", "/mandates")
            self.assertEqual(s, 200)
            self.assertEqual(len(ms["mandates"]), 2)
            # Withdrawing a terminal mandate is a conflict.
            s, err = call("POST", "/mandates/M-A/withdraw")
            self.assertEqual(s, 409, err)
            self.assertEqual(err["error"]["code"], "MANDATE_ALREADY_MATCHED")
            # Unknown match id is a 404.
            s, err = call("GET", "/matches/NOPE")
            self.assertEqual(s, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
