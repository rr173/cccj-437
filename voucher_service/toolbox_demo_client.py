"""Pure-HTTP end-to-end script for the mobile toolbox scheduling feature.

It drives a running ``voucher_service.server`` through the whole story required
by the task:

1. register a business day's toolboxes (id/type/home/earliest departure) and
   directed travel minutes;
2. show a slot with free benches that cannot accept a voucher appointment
   because the only box cannot arrive in time (422 TOOLBOX_SCHEDULE_INFEASIBLE);
3. fix the route and book the appointment -> executable arrangement;
4. register a voucher-free independent borrow that locks the tentatively
   assigned box; the held reservation is automatically switched to another
   not-yet-fixed same-type box;
5. confirmation reporting the locked box is rejected atomically; confirming with
   the unfixed box generates 核销 (receipt/charge) and 补贴 (payment), and the
   actual box+interval becomes fixed;
6. query the per-box timeline with fixed markers.

Run:
    python3 -m voucher_service.toolbox_demo_client --base-url http://127.0.0.1:8013
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.assertions = 0
        self.failures = 0

    def check(self, cond: bool, label: str, detail: str = "") -> None:
        self.assertions += 1
        if cond:
            print(f"  ✅ {label}")
        else:
            self.failures += 1
            print(f"  ❌ {label} {detail}")

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json; charset=utf-8"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"error": {"code": f"HTTP_{exc.code}", "message": raw}}

    def expect_error(self, label: str, method: str, path: str, body: dict, code: str):
        status, payload = self.call(method, path, body)
        actual = payload.get("error", {}).get("code")
        self.check(status >= 400 and actual == code, label,
                   f"status={status} code={actual} expected={code} detail={payload.get('error', {}).get('details')}")
        return payload


def section(title: str) -> None:
    print("\n" + "═" * 78)
    print(f"  {title}")
    print("═" * 78)


def step(n: int, title: str) -> None:
    print(f"\n— 步骤 {n} · {title}")


def render_schedule(sched: dict) -> None:
    for box in sched.get("boxes", []):
        flag = "🔒已固定" if box.get("is_fixed") else "○未固定(可换箱)"
        print(f"    箱号 {box['box_id']}（{box['type']}，出发店 {box['start_store_id']}，"
              f"最早出发 {box['earliest_departure']}） {flag}")
        if not box["segments"]:
            print("      · 当日无占用")
        for seg in box["segments"]:
            who = {"reservation": f"券预约 {seg['ref_id']}"
                                  + (f"（券 {seg.get('voucher_id')}）" if seg.get("voucher_id") else ""),
                   "borrow": f"独立借用 {seg['ref_id']}"}.get(seg["ref_type"], seg["ref_type"])
            pin = "固定" if seg.get("fixed") else "计划(可换)"
            print(f"      · {seg['date']} {seg['start']}-{seg['end']} @ {seg['store_id']} "
                  f"[{pin}] ← {who}")
            print(f"          最早到达 {seg.get('earliest_arrival')}，"
                  f"行车 {seg.get('travel_minutes')} 分钟，路径 {'→'.join(seg.get('route') or [])}，"
                  f"余量 {seg.get('slack_min')} 分钟")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8013")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    c = Client(args.base_url)

    section("移动工具箱调度 · 可执行营业日安排 HTTP 剧本")
    status, health = c.call("GET", "/health")
    c.check(status == 200 and health.get("status") == "ok", "服务健康检查", str(health))
    status, index = c.call("GET", "/")
    c.check(status == 200 and any("/toolbox-schedule" in e for e in index.get("endpoints", [])),
            "接口目录包含工具箱查询入口")

    step(1, "准备门店、账户与联名券（修补权益，时段声明 KIT-R 工具箱要求）")
    c.call("POST", "/accounts", {"id": "ACCT-TB", "name": "修补集市运营"})
    c.call("POST", "/stores", {"id": "ST-TB-BASE", "name": "工具箱停靠大本营",
                               "market_id": "M-WEST", "category": "repair",
                               "local_zone": True, "slots": []})
    status, store = c.call("POST", "/stores", {
        "id": "ST-TB-SVC", "name": "西市便民修补店", "market_id": "M-WEST",
        "category": "repair", "local_zone": True,
        "slots": [{"id": "SL-TB-SVC-1206", "date": "2026-12-06",
                   "start": "09:00", "end": "11:00", "capacity": 8,
                   "rates": {"local_repair": 55.0}, "toolbox_type": "KIT-R"}]})
    c.check(status == 200 and store["id"] == "ST-TB-SVC", "登记带 toolbox_type 的服务时段（台位容量 8）")
    status, voucher = c.call("POST", "/vouchers", {
        "id": "V-TB-DEMO", "holder_id": "ACCT-TB", "locality": "青溪镇",
        "market_scope": ["M-EAST", "M-WEST"], "event_date": "2026-12-06",
        "valid_from": "2026-12-05", "valid_to": "2026-12-08", "review_until": "2026-12-20",
        "shares": [{"id": "SH-REP", "benefit": "local_repair", "units": 1, "unit_cap": 90,
                    "rules": {"local_only": True}}],
        "allocations": {"SH-REP": "C-REPAIR"}})
    voucher_id = voucher.get("voucher", {}).get("id")
    c.check(status == 200 and voucher_id == "V-TB-DEMO", "签发含当地修补权益的联名券",
            json.dumps(voucher, ensure_ascii=False)[:300])

    step(2, "按营业日登记盘点：仅 1 只 KIT-R 箱 TB-01，在大本营 08:00 才可出发；"
            "大本营→服务店行车 90 分钟")
    status, day = c.call("POST", "/toolbox-days", {
        "date": "2026-12-06",
        "boxes": [{"id": "TB-01", "type": "KIT-R", "start_store_id": "ST-TB-BASE",
                   "earliest_departure": "08:00"}],
        "travel": [{"from_store_id": "ST-TB-BASE", "to_store_id": "ST-TB-SVC",
                    "minutes": 90}]})
    c.check(status == 200 and day["schedule"]["ok"], "当日工具箱与有向行车时间登记成功")
    print("    预计最早到达服务店：08:00 + 90 分 = 09:30，晚于时段开始 09:00")

    step(3, "台位有余（8 个台位全空）但工具箱赶不过来：接单被整单拒绝")
    blocked = c.expect_error(
        "预约被 TOOLBOX_SCHEDULE_INFEASIBLE 拒绝（路程不可达）",
        "POST", "/reservations",
        {"voucher_id": "V-TB-DEMO", "share_id": "SH-REP", "account_id": "ACCT-TB",
         "store_id": "ST-TB-SVC", "slot_id": "SL-TB-SVC-1206"},
        "TOOLBOX_SCHEDULE_INFEASIBLE")
    first_reason = (blocked.get("error", {}).get("details", {}).get("failures") or [{}])[0]
    print(f"    原因：{first_reason.get('message')}")
    status, reservations = c.call("GET", "/reservations")
    c.check(all(r["store_id"] != "ST-TB-SVC" for r in reservations["reservations"]),
            "失败办理未留下任何预约")

    step(4, "运营更正行车时间为 45 分钟（08:45 可达），预约受理并排出可执行安排")
    status, _ = c.call("POST", "/toolbox-travel-times", {
        "date": "2026-12-06", "from_store_id": "ST-TB-BASE",
        "to_store_id": "ST-TB-SVC", "minutes": 45})
    c.check(status == 200, "行车时间版本更新为 45 分钟（同日按新登记版本重排）")
    status, res = c.call("POST", "/reservations", {
        "voucher_id": "V-TB-DEMO", "share_id": "SH-REP", "account_id": "ACCT-TB",
        "store_id": "ST-TB-SVC", "slot_id": "SL-TB-SVC-1206"})
    c.check(status == 200 and res["status"] == "held", "预约受理（held）")
    rid = res["id"]
    status, sched = c.call("GET", "/toolbox-schedule?date=2026-12-06")
    seg = next(s for b in sched["boxes"] for s in b["segments"]
               if s.get("ref_id") == rid)
    c.check(seg["box_id"] == "TB-01" and seg["earliest_arrival"] == "08:45"
            and seg["fixed"] is False, "安排：TB-01 08:45 到达，预约箱号暂未固定（可换）")
    render_schedule(sched)

    step(5, "新增同类型箱 TB-02（起始门店即服务店）；登记不用券的独立借用锁定 TB-01")
    status, _ = c.call("POST", "/toolboxes", {
        "date": "2026-12-06", "box_id": "TB-02", "type": "KIT-R",
        "start_store_id": "ST-TB-SVC", "earliest_departure": "08:00"})
    c.check(status == 200, "第二只同类可互换工具箱 TB-02 入盘点")
    status, brw = c.call("POST", "/toolbox-borrows", {
        "id": "BRW-TB-DEMO-1", "date": "2026-12-06", "toolbox_id": "TB-01",
        "store_id": "ST-TB-SVC", "start": "09:00", "end": "11:00",
        "note": "市场管理处独立借用（不占券/台位名额）"})
    c.check(status == 200 and brw["borrow"]["status"] == "active",
            "独立借用登记成功并锁定 TB-01 箱号")
    status, sched = c.call("GET", "/toolbox-schedule?date=2026-12-06")
    moved = next(s for b in sched["boxes"] for s in b["segments"]
                 if s.get("ref_id") == rid)
    c.check(moved["box_id"] == "TB-02" and moved["fixed"] is False,
            "整盘重排：未确认预约换用尚未固定的 TB-02，仍可兑现")
    c.check(sched["fixed_box_ids"] == ["TB-01"], "当前已固定箱号仅 TB-01（借用锁定）")
    render_schedule(sched)

    step(6, "确认时先误报已被借用锁定的 TB-01：整单拒绝且不生成核销/补贴")
    before = c.call("GET", "/receipts")[1]
    blocked2 = c.expect_error(
        "上报 TB-01 确认被拒（该箱此时段已固定给独立借用）",
        "POST", f"/reservations/{rid}/confirm",
        {"signed_at": "2026-12-06T09:30:00", "toolbox_id": "TB-01"},
        "TOOLBOX_SCHEDULE_INFEASIBLE")
    print(f"    原因：{(blocked2.get('error', {}).get('details', {}).get('failures') or [{}])[0].get('message')}")
    after = c.call("GET", "/receipts")[1]
    c.check(len(before["receipts"]) == len(after["receipts"]), "失败确认未留下回执/核销")
    res_list = c.call("GET", "/reservations")[1]["reservations"]
    current = next(r for r in res_list if r["id"] == rid)
    c.check(current["status"] == "held" and current.get("receipt_id") is None,
            "被拒确认后预约仍为 held，未生成回执")

    step(7, "门店按实际使用的 TB-02 确认：可行 -> 生成核销与补贴，箱号时段随确认固定")
    status, conf = c.call("POST", f"/reservations/{rid}/confirm", {
        "signed_at": "2026-12-06T09:30:00", "toolbox_id": "TB-02"})
    c.check(status == 200 and conf["reservation"]["status"] == "confirmed",
            "TB-02 确认成功，预约转 confirmed")
    c.check(conf["receipt"]["toolbox_id"] == "TB-02", "核销回执记录实际箱号 TB-02")
    c.check(conf["charge"]["status"] == "effective" and conf["payment"]["amount"] == 55.0,
            "生成有效核销 charge 与 55 元补贴 payment")
    status, sched = c.call("GET", "/toolbox-schedule?date=2026-12-06")
    c.check(set(sched["fixed_box_ids"]) == {"TB-01", "TB-02"},
            "TB-02 的实际箱号与时段已固定；TB-01 由独立借用固定")
    render_schedule(sched)

    step(8, "查询营业日完整安排（登记版本 + 借用 + 每箱时间线）")
    status, detail = c.call("GET", "/toolbox-days/2026-12-06")
    c.check(status == 200 and len(detail["inventory"]) == 2
            and len(detail["travel_times"]) == 1 and len(detail["borrows"]) == 1,
            "GET /toolbox-days/{date} 返回盘点、行车时间、借用与安排")
    status, days = c.call("GET", "/toolbox-days")
    c.check(any(d["date"] == "2026-12-06" and d["schedule_ok"] for d in days["days"]),
            "GET /toolbox-days 列出营业日且安排可行")

    print("\n" + "═" * 78)
    print(f"  工具箱剧本断言通过 {c.assertions - c.failures} / {c.assertions}，失败 {c.failures}")
    print("═" * 78)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"assertions": c.assertions, "failures": c.failures,
                       "schedule": sched, "day": detail}, fh, ensure_ascii=False, indent=2)
        print(f"  结构化安排已写入 {args.out}")
    return 1 if c.failures else 0


if __name__ == "__main__":
    sys.exit(main())
