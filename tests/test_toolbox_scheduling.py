"""Tests for the mobile toolbox scheduling subsystem.

Covers the new dispatch capability added to the cross-market voucher service:

* 台位有余却因路程无法接单 — slot capacity is free but the day's toolboxes
  cannot reach the store in time (directed travel / missing routes / multi-hop);
* 换用尚未固定的工具箱后仍能兑现预约 — a fixed independent borrow locks the
  box the held reservation was tentatively planned on; the whole-day re-plan
  moves the reservation to another, not-yet-fixed same-type box, and that box
  is then reported at confirmation to generate 核销 + 补贴;
* confirmation pinning (actual box + interval fixed, atomic failure),
  migration whole-result atomicity, cancel release, investigation correction
  never reshuffling actually-used boxes, restart persistence, HTTP smoke and
  concurrency (only simultaneously feasible commitments are accepted).

Run from /workspace:
    python -m unittest tests.test_toolbox_scheduling -v
    bash scripts/run_tests.sh
"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voucher_service.engine import VoucherService  # noqa: E402
from voucher_service.errors import ServiceError  # noqa: E402
from voucher_service.server import make_server  # noqa: E402
from voucher_service.seed import seed_reference_data  # noqa: E402
from voucher_service.state import State  # noqa: E402

DATE = "2026-12-06"


def fresh_service(data_dir=None):
    svc = VoucherService(State(data_dir))
    seed_reference_data(svc)
    svc.create_account({"id": "A-WANG", "name": "王建国"})
    svc.issue_voucher({
        "id": "V1", "code": "JM-TB-01", "holder_id": "A-WANG",
        "locality": "青溪镇", "market_scope": ["M-EAST", "M-WEST"],
        "event_date": DATE, "valid_from": "2026-12-05", "valid_to": "2026-12-08",
        "review_until": "2026-12-20",
        "shares": [
            {"id": "SH-DINE", "benefit": "dining", "units": 1, "unit_cap": 25,
             "rules": {"same_event_day": True}},
            {"id": "SH-REP", "benefit": "local_repair", "units": 1, "unit_cap": 90,
             "rules": {"local_only": True}},
        ],
        "allocations": {"SH-DINE": "C-FOOD", "SH-REP": "C-REPAIR"},
    })
    return svc


def add_toolbox_store(svc, sid, slot_id, *, market="M-WEST", date=DATE,
                      start="09:00", end="11:00", capacity=8,
                      ttype="KIT-R", rate=55.0, local_zone=True, name=None):
    svc.create_store({
        "id": sid, "name": name or sid, "market_id": market,
        "category": "repair", "local_zone": local_zone,
        "slots": [{
            "id": slot_id, "date": date, "start": start, "end": end,
            "capacity": capacity, "rates": {"local_repair": rate},
            **({"toolbox_type": ttype} if ttype else {}),
        }],
    })


def register_box(svc, box_id, *, ttype="KIT-R", home="ST-BASE", ready="08:00",
                 date=DATE):
    return svc.register_toolbox({
        "date": date, "box_id": box_id, "type": ttype,
        "start_store_id": home, "earliest_departure": ready})


def register_edge(svc, a, b, minutes, *, date=DATE):
    return svc.register_travel_times({
        "date": date, "from_store_id": a, "to_store_id": b, "minutes": minutes})


def reserve_repair(svc, store_id, slot_id, *, vid="V1", acct="A-WANG", qty=1):
    return svc.reserve({
        "voucher_id": vid, "share_id": "SH-REP", "account_id": acct,
        "store_id": store_id, "slot_id": slot_id, "qty": qty})


def expect_error(testcase, fn, code):
    try:
        fn()
    except ServiceError as exc:
        testcase.assertEqual(exc.code, code,
                             f"expected {code}, got {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"expected ServiceError {code}")


def reservation_segments(schedule, rid):
    return [seg for box in schedule["boxes"] for seg in box["segments"]
            if seg.get("ref_type") == "reservation" and seg.get("ref_id") == rid]


# ---------------------------------------------------------------------------
# Scenario 1: benches are free but the toolbox cannot get there in time
# ---------------------------------------------------------------------------

class TravelBlockingTests(unittest.TestCase):
    def test_capacity_free_but_travel_too_slow_rejects_and_leaves_nothing(self):
        """台位有余（capacity=8, used=0）却因 TA->TB 行车 90 分钟赶不上 09:00。"""
        svc = fresh_service()
        add_toolbox_store(svc, "ST-TA", "SL-TA", name="甲修补铺",
                          start="09:00", end="11:00", capacity=8)
        add_toolbox_store(svc, "ST-TB", "SL-TB", name="乙修补铺",
                          start="09:00", end="11:00", capacity=8)
        register_box(svc, "TB-1", home="ST-TA", ready="08:00")
        register_edge(svc, "ST-TA", "ST-TB", 90)  # earliest arrival 09:30 > 09:00

        slot = next(s for st in svc.state.data["stores"] for s in st["slots"]
                    if s["id"] == "SL-TB")
        used = sum(1 for r in svc.state.data["reservations"]
                   if r["slot_id"] == "SL-TB" and r["status"] in ("held", "confirmed"))
        self.assertEqual(used, 0)
        self.assertGreaterEqual(int(slot["capacity"]) - used, 1)  # 台位确实有余

        before = json.dumps(svc.state.data, sort_keys=True, default=str)
        err = expect_error(self, lambda: reserve_repair(svc, "ST-TB", "SL-TB"),
                           "TOOLBOX_SCHEDULE_INFEASIBLE")
        after = json.dumps(svc.state.data, sort_keys=True, default=str)
        self.assertEqual(before, after, "失败的预约办理不得留下任何状态/序号痕迹")
        # The precise travel contradiction is reported.
        reasons = err.details["failures"]
        self.assertTrue(any(f.get("reason") == "ARRIVAL_TOO_LATE" for f in reasons),
                        reasons)
        self.assertEqual(len(svc.state.data["reservations"]), 0)

        # Shortening the directed travel to 45 minutes makes arrival 08:45 <= 09:00.
        register_edge(svc, "ST-TA", "ST-TB", 45)  # upsert same directed edge
        res = reserve_repair(svc, "ST-TB", "SL-TB")
        self.assertEqual(res["status"], "held")
        sched = svc.toolbox_schedule(DATE)
        segs = reservation_segments(sched, res["id"])
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        self.assertEqual(seg["box_id"], "TB-1")
        self.assertEqual(seg["earliest_arrival"], "08:45")
        self.assertEqual(seg["travel_minutes"], 45)
        self.assertEqual(seg["route"], ["ST-TA", "ST-TB"])
        self.assertEqual(seg["slack_min"], 15)
        self.assertFalse(seg["fixed"])  # held reservation box is provisional

    def test_missing_route_blocks_and_multi_hop_transit_opens_it(self):
        """缺少可达线路不能跨店；经其他门店中转（多跳最短路）可以。"""
        svc = fresh_service()
        add_toolbox_store(svc, "ST-C1", "SL-C1", start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-C2", "SL-C2", start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-MID", "SL-MID", start="09:00", end="11:00")
        register_box(svc, "TB-9", home="ST-C1", ready="08:00")
        # Only the reverse direction is registered: C2 -> C1 exists, C1 -> C2 none.
        register_edge(svc, "ST-C2", "ST-C1", 10)
        err = expect_error(self, lambda: reserve_repair(svc, "ST-C2", "SL-C2"),
                           "TOOLBOX_SCHEDULE_INFEASIBLE")
        self.assertTrue(any(f.get("reason") == "NO_ROUTE"
                             for f in err.details["failures"]))

        # Build a directed two-hop route C1 -> MID -> C2 (20 + 20 = 40).
        register_edge(svc, "ST-C1", "ST-MID", 20)
        register_edge(svc, "ST-MID", "ST-C2", 20)
        res = reserve_repair(svc, "ST-C2", "SL-C2")
        seg = reservation_segments(svc.toolbox_schedule(DATE), res["id"])[0]
        self.assertEqual(seg["route"], ["ST-C1", "ST-MID", "ST-C2"])
        self.assertEqual(seg["travel_minutes"], 40)
        self.assertEqual(seg["earliest_arrival"], "08:40")

    def test_exact_on_time_arrival_is_allowed_and_waiting_is_free(self):
        """提前或恰好到达都可以：ready 08:00 + 60 分钟 = 时段开始 09:00。"""
        svc = fresh_service()
        add_toolbox_store(svc, "ST-H", "SL-H", start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-S", "SL-S", start="09:00", end="11:00")
        register_box(svc, "TB-EQ", home="ST-H", ready="08:00")
        register_edge(svc, "ST-H", "ST-S", 60)
        res = reserve_repair(svc, "ST-S", "SL-S")
        seg = reservation_segments(svc.toolbox_schedule(DATE), res["id"])[0]
        self.assertEqual(seg["earliest_arrival"], "09:00")
        self.assertEqual(seg["slack_min"], 0)


# ---------------------------------------------------------------------------
# Scenario 2: switch to a not-yet-fixed box and still fulfil the reservation
# ---------------------------------------------------------------------------

class BoxSwapAndFixationTests(unittest.TestCase):
    def _build_two_box_day(self, svc):
        add_toolbox_store(svc, "ST-BASE", "SL-BASE", name="工具箱出发店",
                          start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-SVC", "SL-SVC", name="修补服务店",
                          start="09:00", end="11:00", capacity=5)
        # TB-A starts at BASE and needs 60 min to SVC -> arrives exactly 09:00.
        register_box(svc, "TB-A", home="ST-BASE", ready="08:00")
        register_edge(svc, "ST-BASE", "ST-SVC", 60)
        # TB-B is already at the service store (its home), never fixed yet.
        register_box(svc, "TB-B", home="ST-SVC", ready="08:00")

    def test_fixed_borrow_reassigns_held_reservation_to_unfixed_box_then_confirm(self):
        """锁定 TB-A 的独立借用后，预约自动换用尚未固定的 TB-B；确认 TB-B 才生成核销补贴。"""
        svc = fresh_service()
        self._build_two_box_day(svc)

        res = reserve_repair(svc, "ST-SVC", "SL-SVC")
        # Deterministic plan prefers the lexicographically first feasible box TB-A.
        seg = reservation_segments(svc.toolbox_schedule(DATE), res["id"])[0]
        self.assertEqual(seg["box_id"], "TB-A")
        self.assertFalse(seg["fixed"])

        # Operations register a voucher-free independent borrow pinning TB-A to
        # the same store/time window.  This locks TB-A.
        brw = svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-A", "store_id": "ST-SVC",
            "start": "09:00", "end": "11:00", "note": "独立借用（不占券名额）"})
        self.assertEqual(brw["borrow"]["status"], "active")

        sched = svc.toolbox_schedule(DATE)
        self.assertEqual(sched["fixed_box_ids"], ["TB-A"])  # TB-B still unfixed
        by_box = {b["box_id"]: b["segments"] for b in sched["boxes"]}
        self.assertEqual([s["ref_id"] for s in by_box["TB-A"]], [brw["borrow"]["id"]])
        self.assertTrue(by_box["TB-A"][0]["fixed"])
        moved = reservation_segments(sched, res["id"])
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["box_id"], "TB-B")  # switched to unfixed box
        self.assertFalse(moved[0]["fixed"])

        # Reporting the locked TB-A at confirmation must be rejected whole-sale:
        # no receipt / charge / payment is generated and the reservation stays held.
        n_rcp = len(svc.state.data["receipts"])
        n_chg = len(svc.state.data["charges"])
        n_pay = len(svc.state.data["payments"])
        err = expect_error(self, lambda: svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00", "toolbox_id": "TB-A"}),
            "TOOLBOX_SCHEDULE_INFEASIBLE")
        self.assertTrue(any(f.get("reason") in ("ARRIVAL_TOO_LATE", "NO_BOX_CAN_SERVE")
                            for f in err.details["failures"]))
        self.assertEqual(len(svc.state.data["receipts"]), n_rcp)
        self.assertEqual(len(svc.state.data["charges"]), n_chg)
        self.assertEqual(len(svc.state.data["payments"]), n_pay)
        self.assertEqual(svc.state.get("reservations", res["id"])["status"], "held")

        # The store instead reports the not-yet-fixed TB-B -> feasible -> 核销 + 补贴.
        out = svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00", "toolbox_id": "TB-B"})
        self.assertEqual(out["reservation"]["status"], "confirmed")
        self.assertEqual(out["reservation"]["toolbox_id"], "TB-B")
        self.assertEqual(out["receipt"]["toolbox_id"], "TB-B")
        self.assertEqual(out["charge"]["status"], "effective")
        self.assertEqual(out["payment"]["status"], "payable")
        self.assertEqual(out["payment"]["amount"], 55.0)

        # The actual box + interval are now fixed and visible in the arrangement.
        final = svc.toolbox_schedule(DATE)
        self.assertEqual(set(final["fixed_box_ids"]), {"TB-A", "TB-B"})
        confirmed_seg = reservation_segments(final, res["id"])[0]
        self.assertEqual(confirmed_seg["box_id"], "TB-B")
        self.assertTrue(confirmed_seg["fixed"])
        self.assertEqual(confirmed_seg["fixed_box"], "TB-B")
        # Day detail exposes registration, edges, borrows and the plan together.
        detail = svc.toolbox_day_detail(DATE)
        self.assertEqual({b["box_id"] for b in detail["inventory"]}, {"TB-A", "TB-B"})
        self.assertEqual(len(detail["travel_times"]), 1)
        self.assertEqual(len(detail["borrows"]), 1)

    def test_confirm_gate_validates_reported_box(self):
        svc = fresh_service()
        add_toolbox_store(svc, "ST-SVC", "SL-SVC")
        register_box(svc, "TB-1", home="ST-SVC")
        register_box(svc, "TB-OTHER", ttype="OTHER-KIT", home="ST-SVC")
        res = reserve_repair(svc, "ST-SVC", "SL-SVC")

        expect_error(self, lambda: svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00"}), "TOOLBOX_ID_REQUIRED")
        expect_error(self, lambda: svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00", "toolbox_id": "TB-GHOST"}),
            "TOOLBOX_NOT_REGISTERED")
        expect_error(self, lambda: svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00", "toolbox_id": "TB-OTHER"}),
            "TOOLBOX_TYPE_MISMATCH")
        # Nothing was written by any failed confirmation.
        self.assertEqual(svc.state.get("reservations", res["id"])["status"], "held")
        self.assertEqual(len(svc.state.data["receipts"]), 0)
        out = svc.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T09:30:00", "toolbox_id": "TB-1"})
        self.assertEqual(out["reservation"]["status"], "confirmed")

    def test_independent_borrow_locks_box_without_consuming_slot_capacity(self):
        svc = fresh_service()
        add_toolbox_store(svc, "ST-SVC", "SL-SVC", capacity=1)
        register_box(svc, "TB-1", home="ST-SVC")
        # Borrow in a different interval on the same box/store is compatible and
        # does not touch the reservation slot capacity.
        brw = svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-1", "store_id": "ST-SVC",
            "start": "13:00", "end": "14:00", "note": "午后独立借用"})
        self.assertEqual(brw["borrow"]["id"].startswith("BRW-"), True)
        res = reserve_repair(svc, "ST-SVC", "SL-SVC")  # slot capacity is 1
        self.assertEqual(res["status"], "held")
        chain = [s for b in svc.toolbox_schedule(DATE)["boxes"]
                 for s in b["segments"] if b["box_id"] == "TB-1"]
        self.assertEqual([(s["ref_type"], s["start"], s["end"]) for s in chain],
                         [("reservation", "09:00", "11:00"),
                          ("borrow", "13:00", "14:00")])
        # Overlapping second borrow on the same pinned box is impossible.
        expect_error(self, lambda: svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-1", "store_id": "ST-SVC",
            "start": "10:00", "end": "10:30"}), "TOOLBOX_SCHEDULE_INFEASIBLE")
        # Invalid intervals are rejected as input errors.
        expect_error(self, lambda: svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-1", "store_id": "ST-SVC",
            "start": "14:00", "end": "13:00"}), "BORROW_INTERVAL_INVALID")
        # Cancelling the borrow releases the fixed lock.
        cancelled = svc.cancel_toolbox_borrow(brw["borrow"]["id"])
        self.assertEqual(cancelled["borrow"]["status"], "cancelled")
        self.assertNotIn("TB-1", svc.toolbox_schedule(DATE)["fixed_box_ids"])


# ---------------------------------------------------------------------------
# Migration / cancel interact with the same whole-day plan
# ---------------------------------------------------------------------------

class MigrationCancelTests(unittest.TestCase):
    def test_failed_migration_keeps_old_reservation_and_original_occupancy(self):
        svc = fresh_service()
        add_toolbox_store(svc, "ST-MA", "SL-MA", date="2026-12-07",
                          start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-MB", "SL-MB", date="2026-12-07",
                          start="09:00", end="11:00")
        register_box(svc, "TB-M", home="ST-MA", ready="08:00", date="2026-12-07")
        register_edge(svc, "ST-MA", "ST-MB", 90, date="2026-12-07")
        res = reserve_repair(svc, "ST-MA", "SL-MA")
        svc.close_store("ST-MA", {"reason": "店主临时停业"})

        before = json.dumps(svc.state.data, sort_keys=True, default=str)
        expect_error(self, lambda: svc.migrate_reservation(res["id"], {
            "target_store_id": "ST-MB", "target_slot_id": "SL-MB",
            "consent": True, "consent_by": "A-WANG"}),
            "TOOLBOX_SCHEDULE_INFEASIBLE")
        after = json.dumps(svc.state.data, sort_keys=True, default=str)
        self.assertEqual(before, after, "失败的改迁必须整体回滚（旧预约与原占用仍有效）")
        self.assertEqual(svc.state.get("reservations", res["id"])["status"], "held")
        self.assertEqual(svc.state.data["migrations"], [])
        # The old demand is still in the day arrangement at ST-MA.
        old_seg = reservation_segments(svc.toolbox_schedule("2026-12-07"), res["id"])[0]
        self.assertEqual(old_seg["store_id"], "ST-MA")

        # Fix the route -> the release-old/occupy-new result is feasible.
        register_edge(svc, "ST-MA", "ST-MB", 30, date="2026-12-07")
        out = svc.migrate_reservation(res["id"], {
            "target_store_id": "ST-MB", "target_slot_id": "SL-MB",
            "consent": True, "consent_by": "A-WANG"})
        self.assertEqual(out["old_reservation"]["status"], "migrated")
        self.assertEqual(out["new_reservation"]["status"], "held")
        new_seg = reservation_segments(
            svc.toolbox_schedule("2026-12-07"), out["new_reservation"]["id"])[0]
        self.assertEqual(new_seg["store_id"], "ST-MB")
        self.assertEqual(new_seg["earliest_arrival"], "08:30")

    def test_cancel_releases_toolbox_demand_for_later_booking(self):
        svc = fresh_service()
        # Second voucher so two independent repair units exist.
        svc.issue_voucher({
            "id": "V2", "holder_id": "A-WANG", "locality": "青溪镇",
            "market_scope": ["M-EAST", "M-WEST"],
            "event_date": DATE, "valid_from": "2026-12-05", "valid_to": "2026-12-08",
            "review_until": "2026-12-20",
            "shares": [{"id": "SH-REP", "benefit": "local_repair", "units": 1,
                        "unit_cap": 90, "rules": {"local_only": True}}],
            "allocations": {"SH-REP": "C-REPAIR"}})
        add_toolbox_store(svc, "ST-A", "SL-A1", start="09:00", end="11:00")
        add_toolbox_store(svc, "ST-B", "SL-B2", start="11:30", end="13:30")
        register_box(svc, "TB-1", home="ST-A", ready="08:00")
        register_edge(svc, "ST-A", "ST-B", 60)
        r1 = reserve_repair(svc, "ST-A", "SL-A1", vid="V1")
        # With r1 ending 11:00, departure + 60 min reaches B at 12:00 > 11:30.
        expect_error(self, lambda: reserve_repair(svc, "ST-B", "SL-B2", vid="V2"),
                     "TOOLBOX_SCHEDULE_INFEASIBLE")
        svc.cancel_reservation(r1["id"])
        r2 = reserve_repair(svc, "ST-B", "SL-B2", vid="V2")
        seg = reservation_segments(svc.toolbox_schedule(DATE), r2["id"])[0]
        self.assertEqual(seg["box_id"], "TB-1")
        # Without r1 the box starts from home ST-A at 08:00 and arrives 09:00.
        self.assertEqual(seg["earliest_arrival"], "09:00")


# ---------------------------------------------------------------------------
# Investigation correction must not reshuffle the actually used box
# ---------------------------------------------------------------------------

class InvestigationToolboxTests(unittest.TestCase):
    def _build_duplicate_with_box(self, svc):
        # Enable toolbox requirements on the seeded repair slots used by the
        # classic duplicate-correction scenario.
        for store in svc.state.data["stores"]:
            if store["id"] in ("ST-REPAIR-OLD", "ST-REPAIR-NEW"):
                for slot in store["slots"]:
                    slot["toolbox_type"] = "KIT-R"
        register_box(svc, "TB-OLD", home="ST-REPAIR-OLD", ready="08:00")
        r1 = reserve_repair(svc, "ST-REPAIR-OLD", "SL-REP-OLD-1206")
        c1 = svc.confirm_reservation(r1["id"], {
            "signed_at": f"{DATE}T10:05:00", "toolbox_id": "TB-OLD"})
        svc.pay_payment(c1["payment"]["id"])
        r0 = svc.submit_receipt({
            "voucher_id": "V1", "share_id": "SH-REP", "account_id": "A-WANG",
            "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
            "signed_at": f"{DATE}T08:40:00"})
        inv = svc.investigate({"receipt_ids": [c1["receipt"]["id"], r0["id"]],
                               "operator": "reviewer"})
        return r1, c1, r0, inv

    def test_investigation_keeps_actual_box_fixed_and_supplement_adds_no_occupancy(self):
        svc = fresh_service()
        r1, c1, r0, inv = self._build_duplicate_with_box(svc)
        self.assertEqual(inv["investigation"]["adopted_id"], r0["id"])

        schedule = svc.toolbox_schedule(DATE)
        res_segs = [(b["box_id"], s["ref_id"], s["store_id"], s["fixed"])
                    for b in schedule["boxes"] for s in b["segments"]
                    if s["ref_type"] == "reservation"]
        # The actual box used by the original confirmed service stays pinned at
        # ST-REPAIR-OLD 09:00-11:00; the adopted supplementary at NEW creates
        # no toolbox segment.
        self.assertEqual(res_segs, [("TB-OLD", r1["id"], "ST-REPAIR-OLD", True)])
        syn = [r for r in svc.state.data["reservations"]
               if r.get("source") == "supplementary_adoption"]
        self.assertEqual(len(syn), 1)
        self.assertTrue(syn[0].get("toolbox_exempt"))
        self.assertNotIn("toolbox_id", syn[0])

        # The corrected accounting (old charge reversed, new charge/payment) is
        # still the existing investigation behaviour.
        self.assertEqual(svc.state.get("receipts", c1["receipt"]["id"])["status"],
                         "overturned")
        self.assertEqual(inv["new_payment"]["amount"], 85.0)

        # The fixed historical box-time cannot be re-booked to anyone else.
        expect_error(self, lambda: svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-OLD", "store_id": "ST-REPAIR-OLD",
            "start": "09:00", "end": "11:00"}), "TOOLBOX_SCHEDULE_INFEASIBLE")
        # Integrity checks (including the toolbox day check) all pass.
        for chk in svc.integrity_checks():
            self.assertTrue(chk["ok"], chk)

    def test_supplementary_receipt_alone_adds_no_toolbox_demand(self):
        svc = fresh_service()
        add_toolbox_store(svc, "ST-REP-NEW", "SL-REP-NEW-X", market="M-EAST",
                          start="08:00", end="10:00", rate=85.0)
        register_box(svc, "TB-1", home="ST-REP-NEW")
        svc.submit_receipt({
            "voucher_id": "V1", "share_id": "SH-REP", "account_id": "A-WANG",
            "store_id": "ST-REP-NEW", "slot_id": "SL-REP-NEW-X",
            "signed_at": f"{DATE}T08:40:00"})
        sched = svc.toolbox_schedule(DATE)
        self.assertEqual(sum(b["segment_count"] for b in sched["boxes"]), 0)


# ---------------------------------------------------------------------------
# Persistence / restart
# ---------------------------------------------------------------------------

class PersistenceTests(unittest.TestCase):
    def test_arrangement_and_fixations_survive_restart(self):
        tmp = tempfile.mkdtemp()
        svc = fresh_service(tmp)
        svc.register_toolbox_day({
            "date": DATE,
            "boxes": [
                {"box_id": "TB-P1", "type": "KIT-R", "start_store_id": "ST-REPAIR-OLD",
                 "earliest_departure": "08:00"},
                {"box_id": "TB-P2", "type": "KIT-R", "start_store_id": "ST-REPAIR-NEW",
                 "earliest_departure": "08:00"},
            ],
            "travel": [{"from_store_id": "ST-REPAIR-OLD", "to_store_id": "ST-REPAIR-NEW",
                        "minutes": 60}],
        })
        # Seeded repair slots are not toolbox-enabled yet; enable the NEW slot.
        for store in svc.state.data["stores"]:
            if store["id"] == "ST-REPAIR-NEW":
                for slot in store["slots"]:
                    slot["toolbox_type"] = "KIT-R"
        res = reserve_repair(svc, "ST-REPAIR-NEW", "SL-REP-NEW-1206")
        svc.register_toolbox_borrow({
            "date": DATE, "toolbox_id": "TB-P1", "store_id": "ST-REPAIR-OLD",
            "start": "09:00", "end": "11:00", "note": "重启前登记的固定借用"})
        svc.state.save()
        self.assertTrue((Path(tmp) / "state.json").exists())

        reloaded = VoucherService(State(tmp))
        sched = reloaded.toolbox_schedule(DATE)
        by_box = {b["box_id"]: b for b in sched["boxes"]}
        self.assertTrue(by_box["TB-P1"]["is_fixed"])
        self.assertEqual([s["ref_id"] for s in by_box["TB-P1"]["segments"]],
                         [b["id"] for b in reloaded.state.data["toolbox_borrows"]])
        seg = reservation_segments(sched, res["id"])[0]
        # TB-P1 is locked at OLD; the held reservation is planned on TB-P2.
        self.assertEqual(seg["box_id"], "TB-P2")
        self.assertFalse(seg["fixed"])
        # The commitment is still enforceable after restart.
        out = reloaded.confirm_reservation(
            res["id"], {"signed_at": f"{DATE}T08:50:00", "toolbox_id": "TB-P2"})
        self.assertEqual(out["reservation"]["toolbox_id"], "TB-P2")
        reloaded.state.save()

        # A second restart sees the confirmation fixation.
        again = VoucherService(State(tmp))
        final = again.toolbox_schedule(DATE)
        self.assertEqual(set(final["fixed_box_ids"]), {"TB-P1", "TB-P2"})
        self.assertTrue(reservation_segments(final, res["id"])[0]["fixed"])


# ---------------------------------------------------------------------------
# HTTP + concurrency
# ---------------------------------------------------------------------------

class HttpToolboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.svc = fresh_service(self.tmp)
        self.httpd: ThreadingHTTPServer = make_server("127.0.0.1", 0, self.svc)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_http_flow_travel_block_then_swap_and_confirm(self):
        status, idx = self.call("GET", "/")
        self.assertEqual(status, 200)
        joined = "\n".join(idx["endpoints"])
        self.assertIn("GET  /toolbox-schedule", joined)
        self.assertIn("POST /toolbox-borrows", joined)
        # Register the two stores first (the box home may have no service slot).
        status, base = self.call("POST", "/stores", {
            "id": "ST-BASE", "name": "工具箱大本营", "market_id": "M-WEST",
            "category": "repair", "local_zone": True, "slots": []})
        self.assertEqual(status, 200, base)
        status, store = self.call("POST", "/stores", {
            "id": "ST-HTTP-SVC", "name": "HTTP修补店", "market_id": "M-WEST",
            "category": "repair", "local_zone": True,
            "slots": [{"id": "SL-HTTP", "date": DATE, "start": "09:00", "end": "11:00",
                       "capacity": 5, "rates": {"local_repair": 55.0},
                       "toolbox_type": "KIT-R"}]})
        self.assertEqual(status, 200, store)
        # Bulk day registration: only TB-A at BASE + a too-slow directed edge.
        status, day = self.call("POST", "/toolbox-days", {
            "date": DATE,
            "boxes": [
                {"id": "TB-A", "type": "KIT-R", "start_store_id": "ST-BASE",
                 "earliest_departure": "08:00"}],
            "travel": [{"from_store_id": "ST-BASE", "to_store_id": "ST-HTTP-SVC",
                        "minutes": 90}]})
        self.assertEqual(status, 200, day)
        self.assertTrue(day["schedule"]["ok"])

        status, voucher = self.call("POST", "/vouchers", {
            "id": "V-HTTP", "holder_id": "A-WANG", "locality": "青溪镇",
            "market_scope": ["M-EAST", "M-WEST"], "event_date": DATE,
            "valid_from": "2026-12-05", "valid_to": "2026-12-08",
            "review_until": "2026-12-20",
            "shares": [{"id": "SH-REP", "benefit": "local_repair", "units": 1,
                        "unit_cap": 90, "rules": {"local_only": True}}],
            "allocations": {"SH-REP": "C-REPAIR"}})
        self.assertEqual(status, 200, voucher)

        # 台位有余（capacity 5）但行车 90 分钟赶不上 09:00 -> 422，无预约留下。
        status, err = self.call("POST", "/reservations", {
            "voucher_id": "V-HTTP", "share_id": "SH-REP", "account_id": "A-WANG",
            "store_id": "ST-HTTP-SVC", "slot_id": "SL-HTTP"})
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "TOOLBOX_SCHEDULE_INFEASIBLE")
        self.assertEqual(len(self.svc.state.data["reservations"]), 0)

        # Improve the route to exactly 60 minutes (arrival 09:00) -> accepted.
        status, _ = self.call("POST", "/toolbox-travel-times", {
            "date": DATE, "from_store_id": "ST-BASE", "to_store_id": "ST-HTTP-SVC",
            "minutes": 60})
        self.assertEqual(status, 200)
        status, res = self.call("POST", "/reservations", {
            "voucher_id": "V-HTTP", "share_id": "SH-REP", "account_id": "A-WANG",
            "store_id": "ST-HTTP-SVC", "slot_id": "SL-HTTP"})
        self.assertEqual(status, 200, res)
        rid = res["id"]
        status, sched = self.call("GET", f"/toolbox-schedule?date={DATE}")
        self.assertEqual(status, 200)
        seg = reservation_segments(sched, rid)[0]
        self.assertEqual(seg["box_id"], "TB-A")
        self.assertEqual(seg["earliest_arrival"], "09:00")

        # Add a second same-type box already at the service store (unfixed).
        status, tb = self.call("POST", "/toolboxes", {
            "date": DATE, "box_id": "TB-B", "type": "KIT-R",
            "start_store_id": "ST-HTTP-SVC", "earliest_departure": "08:00"})
        self.assertEqual(status, 200, tb)

        # Lock TB-A with an independent borrow over HTTP; plan must switch the
        # held reservation to the not-yet-fixed TB-B.
        status, brw = self.call("POST", "/toolbox-borrows", {
            "id": "BRW-HTTP-1", "date": DATE, "toolbox_id": "TB-A",
            "store_id": "ST-HTTP-SVC", "start": "09:00", "end": "11:00"})
        self.assertEqual(status, 200, brw)
        status, sched = self.call("GET", f"/toolbox-schedule?date={DATE}")
        moved = reservation_segments(sched, rid)[0]
        self.assertEqual(moved["box_id"], "TB-B")
        self.assertFalse(moved["fixed"])
        self.assertEqual(sched["fixed_box_ids"], ["TB-A"])

        # Confirm with the actual TB-B -> 200 and 核销/补贴 generated.
        status, conf = self.call("POST", f"/reservations/{rid}/confirm", {
            "signed_at": f"{DATE}T09:40:00", "toolbox_id": "TB-B"})
        self.assertEqual(status, 200, conf)
        self.assertEqual(conf["reservation"]["toolbox_id"], "TB-B")
        self.assertIn("charge", conf)
        self.assertIn("payment", conf)
        self.assertEqual(conf["payment"]["amount"], 55.0)

        status, detail = self.call("GET", f"/toolbox-days/{DATE}")
        self.assertEqual(status, 200)
        self.assertEqual(len(detail["inventory"]), 2)
        self.assertEqual(len(detail["borrows"]), 1)
        status, boxes = self.call("GET", f"/toolboxes?date={DATE}")
        self.assertEqual(status, 200)
        self.assertEqual(len(boxes["toolboxes"]), 2)
        status, borrows = self.call("GET", f"/toolbox-borrows?date={DATE}")
        self.assertEqual(status, 200)
        self.assertEqual(len(borrows["borrows"]), 1)
        status, days = self.call("GET", "/toolbox-days")
        self.assertEqual(status, 200)
        self.assertIn(DATE, {d["date"] for d in days["days"]})

    def test_concurrent_borrows_only_one_feasible_commitment_accepted(self):
        """并发请求串行化整单校验：同一箱同一时段的借用只有一个能成功。"""
        self.svc.create_store({"id": "ST-HTTP-SVC", "name": "并发修补店",
                               "market_id": "M-WEST", "category": "repair",
                               "local_zone": True, "slots": []})
        self.svc.register_toolbox({
            "date": DATE, "box_id": "TB-CONC", "type": "KIT-R",
            "start_store_id": "ST-HTTP-SVC", "earliest_departure": "08:00"})
        results = []
        lock = threading.Lock()

        def borrow(i):
            status, payload = self.call("POST", "/toolbox-borrows", {
                "id": f"BRW-CONC-{i:02d}", "date": DATE,
                "toolbox_id": "TB-CONC", "store_id": "ST-HTTP-SVC",
                "start": "10:00", "end": "11:00", "note": f"并发 {i}"})
            with lock:
                results.append((i, status, payload.get("error", {}).get("code")))

        threads = [threading.Thread(target=borrow, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        ok = [r for r in results if r[1] == 200]
        rejected = [r for r in results if r[1] == 422]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(rejected), 7, results)
        self.assertTrue(all(code == "TOOLBOX_SCHEDULE_INFEASIBLE"
                            for _, _, code in rejected), results)
        # Exactly one borrow row persisted; no partial writes from losers.
        rows = [b for b in self.svc.state.data["toolbox_borrows"]
                if b["id"].startswith("BRW-CONC-")]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "active")


if __name__ == "__main__":
    unittest.main(verbosity=2)
