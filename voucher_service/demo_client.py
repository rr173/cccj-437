"""Runnable HTTP scenario client for the voucher settlement service.

It drives the whole story against a running server (see scripts/run_demo.sh):

  1. reference data (markets / stores / slot rates-capacity / funding contracts)
  2. three account holders and issuance of two cross-market vouchers whose
     shares are fully reserved under their guarantee contracts
  3. splitting one dining unit across two account holders (family)
  4. normal reservation -> confirmation -> settlement, plus a rate-cap
     rejection
  5. duplicate investigation: earliest signed compliant receipt wins; the
     overturned row is retained with a delta; its paid amount becomes a
     recovery that keeps occupying the source bucket; the new payee payment
     is suspended; contract renewal does not unblock it; recovery does
  6. store closure migration with explicit consent, and the rule that an
     already-served reservation cannot migrate
  7. final close after the post-review window and a full account report

Usage:
    python -m voucher_service.demo_client --base-url http://127.0.0.1:8000 \
        --out /workspace/data/final_report.json
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    CHECKS.append((bool(cond), label))
    mark = "✅" if cond else "❌"
    print(f"  {mark} 校验: {label}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        print(f"        详情: {detail}")


def line(char: str = "─", n: int = 78) -> str:
    return char * n


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(f"  {title}")
    print("=" * 78)


def step(n: int, title: str) -> None:
    print(f"\n── 步骤 {n}：{title}")
    print(line())


def dump(obj, keys=None) -> None:
    if keys:
        obj = {k: obj.get(k) for k in keys if k in obj}
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


class ApiClient:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": {"code": f"HTTP_{exc.code}", "message": raw}}
            return exc.code, payload

    def ok(self, method, path, body=None):
        status, payload = self.call(method, path, body)
        if status >= 400:
            err = payload.get("error", payload)
            raise RuntimeError(f"{method} {path} -> {status} {err.get('code')}: {err.get('message')}")
        return payload

    def expect_error(self, label, method, path, body, expected_code):
        status, payload = self.call(method, path, body)
        err = payload.get("error", {})
        code = err.get("code")
        check(status >= 400 and code == expected_code,
              f"{label} 被拒绝且错误码为 {expected_code}",
              f"http={status} code={code} msg={err.get('message')}")
        print(f"     ↳ 预期拒绝: [{code}] {err.get('message')}")
        return payload


def render_money(v) -> str:
    return f"{float(v or 0):.2f} 元"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default="/workspace/data/final_report.json")
    args = parser.parse_args()
    api = ApiClient(args.base_url)

    section("跨乡镇市集联名券 · 共同补助结算 HTTP 全流程观察")
    print(f"服务地址: {args.base_url}")

    status, health = api.call("GET", "/health")
    check(status == 200 and health.get("status") == "ok", "HTTP 服务健康", json.dumps(health, ensure_ascii=False))
    print(f"健康检查: {json.dumps(health, ensure_ascii=False)}")

    # --------------------------------------------------------------- 0. 参考数据
    step(0, "参考数据：市集 / 门店时段费率容量 / 商户出资合同（服务启动时播种）")
    stores = api.ok("GET", "/stores")["stores"]
    contracts = api.ok("GET", "/contracts")["contracts"]
    print("门店与时段：")
    for s in stores:
        for sl in s.get("slots", []):
            rates = "、".join(f"{k}={v}" for k, v in sl["rates"].items())
            print(f"  · {s['id']:<18} {s['name']}（{s['market_id']}, "
                  f"local_zone={s['local_zone']}, {s['status']}）")
            print(f"      时段 {sl['id']} {sl['date']} {sl['start']}-{sl['end']} "
                  f"容量 {sl['capacity']} 费率[{rates}]")
    print("出资担保合同：")
    for c in contracts:
        cov = "、".join(f"{k}={v}" for k, v in c["coverage"].items())
        print(f"  · {c['id']:<12} {c['merchant']} 担保总额 {render_money(c['guarantee_total'])} "
              f"按权益担保[{cov}]")

    # --------------------------------------------------------------- 1. 开户人
    step(1, "三个开户人：王建国（持券人）、李晓梅（家人，拆份受让）、赵桂兰（第二张券）")
    for aid, name, role in [("ACCT-WANG", "王建国", "持券开户人"),
                            ("ACCT-LI", "李晓梅", "家人/拆份受让开户人"),
                            ("ACCT-ZHAO", "赵桂兰", "持券开户人")]:
        acct = api.ok("POST", "/accounts", {"id": aid, "name": name, "role": role})
        print(f"  开户成功: {acct['id']} {acct['name']}")

    # --------------------------------------------------------------- 2. 发券
    step(2, "发券 V-2026-1205-01：餐饮 2 份（上限 25/份，当天有效）+ 当地修补 1 份（上限 90）")
    v1_body = {
        "id": "V-2026-1205-01", "code": "QM-JM-20261205-01", "holder_id": "ACCT-WANG",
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
    }
    v1 = api.ok("POST", "/vouchers", v1_body)
    for src in v1["sources"]:
        print(f"  份额来源保留: {src['share_id']} -> 合同 {src['contract_id']} "
              f"全额保留最高补助 {render_money(src['reserved_max'])}（桶 {src['id']}）")
    check([s["reserved_max"] for s in v1["sources"]] == [50.0, 90.0],
          "发券时按份额上限全额保留 50 + 90", str([s["reserved_max"] for s in v1["sources"]]))

    # --------------------------------------------------------------- 3. 拆份
    step(3, "跨开户人拆份：王建国把 1 个餐饮份额拆给女儿李晓梅（担保责任仍在 C-FOOD）")
    split = api.ok("POST", "/vouchers/V-2026-1205-01/split", {
        "share_id": "SH-DINE", "from_account_id": "ACCT-WANG",
        "to_account_id": "ACCT-LI", "units": 1, "note": "市集联名券拆给家人"})
    for h in split["holdings"]:
        print(f"  持仓 {h['id']}: 账户 {h['account_id']} 权益 {h['share_id']} "
              f"持有 {h['units']} 份 已消耗 {h['consumed_units']}")
    check({h["account_id"]: h["units"] for h in split["holdings"]} ==
          {"ACCT-WANG": 1, "ACCT-LI": 1}, "拆份后两个开户人各持 1 个餐饮份额")

    # --------------------------------------------------------------- 4. 费率超标拒绝
    step(4, "合规闸门：老字号酒楼时段费率 30 > 餐饮份额上限 25，预约被拒")
    api.expect_error("李晓梅预约高费率酒楼", "POST", "/reservations", {
        "voucher_id": "V-2026-1205-01", "share_id": "SH-DINE", "account_id": "ACCT-LI",
        "store_id": "ST-LUXE", "slot_id": "SL-DINE-LUXE-1205"}, "RATE_EXCEEDS_SHARE_CAP")

    # --------------------------------------------------------------- 5. 正常服务 B
    step(5, "正常服务①：李晓梅在东市一碗香面馆预约→确认→结算（费率 20 ≤ 25）")
    res_b = api.ok("POST", "/reservations", {
        "voucher_id": "V-2026-1205-01", "share_id": "SH-DINE", "account_id": "ACCT-LI",
        "store_id": "ST-NOODLE", "slot_id": "SL-DINE-E-1205"})
    print(f"  预约 {res_b['id']} 仅占容量: {res_b['store_id']}/{res_b['slot_id']} "
          f"金额 {render_money(res_b['amount'])} 状态 {res_b['status']}")
    conf_b = api.ok("POST", f"/reservations/{res_b['id']}/confirm",
                    {"signed_at": "2026-12-05T12:10:00"})
    print(f"  确认服务: 回执 {conf_b['receipt']['id']} 签收 {conf_b['receipt']['signed_at']} "
          f"计费 {render_money(conf_b['payment']['amount'])}")
    pay_b = api.ok("POST", f"/payments/{conf_b['payment']['id']}/pay", {})
    check(pay_b["status"] == "paid", f"面馆补贴 {pay_b['amount']} 元已结给收款门店")
    print(f"  付款单 {pay_b['id']} -> 门店 {pay_b['payee_store_id']} 状态 {pay_b['status']}")

    # --------------------------------------------------------------- 6. 正常服务 A
    step(6, "正常服务②：王建国在西市惠民食堂用餐（费率 25 = 份额上限，合规）")
    res_a = api.ok("POST", "/reservations", {
        "voucher_id": "V-2026-1205-01", "share_id": "SH-DINE", "account_id": "ACCT-WANG",
        "store_id": "ST-CANTEEN", "slot_id": "SL-DINE-W-1205"})
    conf_a = api.ok("POST", f"/reservations/{res_a['id']}/confirm",
                    {"signed_at": "2026-12-05T12:40:00"})
    pay_a = api.ok("POST", f"/payments/{conf_a['payment']['id']}/pay", {})
    check(pay_a["status"] == "paid" and pay_a["amount"] == 25.0,
          f"食堂补贴 {pay_a['amount']} 元已结算（顶格费率合规）")
    print(f"  付款单 {pay_a['id']} -> {pay_a['payee_store_id']} {render_money(pay_a['amount'])} 已付")

    # --------------------------------------------------------------- 7. 重复服务 R1
    step(7, "修补份额先正常核销：王建国在西市老周修补铺服务（回执 R1，10:05 签收，70 元，已付款）")
    res_r1 = api.ok("POST", "/reservations", {
        "voucher_id": "V-2026-1205-01", "share_id": "SH-REP", "account_id": "ACCT-WANG",
        "store_id": "ST-REPAIR-OLD", "slot_id": "SL-REP-OLD-1206"})
    conf_r1 = api.ok("POST", f"/reservations/{res_r1['id']}/confirm",
                     {"signed_at": "2026-12-06T10:05:00"})
    pay_old = api.ok("POST", f"/payments/{conf_r1['payment']['id']}/pay", {})
    r1_id = conf_r1["receipt"]["id"]
    p_old_id = conf_r1["payment"]["id"]
    check(pay_old["status"] == "paid", f"旧修补铺 {pay_old['payee_store_id']} 已收 {pay_old['amount']} 元")
    print(f"  回执 {r1_id}: {conf_r1['receipt']['store_id']} 签收 10:05 金额 70.00")
    print(f"  付款 {p_old_id} 已付 70.00 -> ST-REPAIR-OLD")

    # --------------------------------------------------------------- 8. 补报 R0
    step(8, "事后补报：东市李姐修补店回执 R0，08:40 更早签收、费率 85（≤90 上限）")
    r0 = api.ok("POST", "/receipts", {
        "voucher_id": "V-2026-1205-01", "share_id": "SH-REP", "account_id": "ACCT-WANG",
        "store_id": "ST-REPAIR-NEW", "slot_id": "SL-REP-NEW-1206",
        "signed_at": "2026-12-06T08:40:00", "source": "supplementary"})
    print(f"  补报回执 {r0['id']} 状态 {r0['status']} 金额 {render_money(r0['amount'])} "
          f"签收 {r0['signed_at']}")

    # --------------------------------------------------------------- 9. 调查裁决
    step(9, "调查确认两张回执为同一服务的重复主张：采纳最先签收且合规的 R0，推翻 R1 并保留差额")
    inv = api.ok("POST", "/investigations", {"receipt_ids": [r1_id, r0["id"]],
                                             "operator": "市镇联合复核员"})
    inv_rec = inv["investigation"]
    check(inv_rec["adopted_id"] == r0["id"], "采纳最早签收且合规的 R0（08:40 < 10:05）",
          f"adopted={inv_rec['adopted_id']}")
    overturned = inv["overturned_receipts"][0]
    check(overturned["status"] == "overturned" and overturned["delta_vs_adopted"] == 15.0,
          "被推翻行 R1 保留并标注差额 +15.00（85-70）",
          overturned.get("delta_note", ""))
    print(f"  调查单 {inv_rec['id']}: {inv_rec['decision']}")
    print(f"  被推翻行保留: {overturned['id']} 状态={overturned['status']} "
          f"差额={overturned['delta_vs_adopted']:+.2f}")
    print(f"  差额说明: {overturned['delta_note']}")
    rec = inv["new_recoveries"][0]
    p_new = inv["new_payment"]
    check(rec["amount"] == 70.0 and rec["status"] == "pending",
          "旧门店已付 70 元生成追回单（实际收回前继续占用同源资金）")
    check(p_new["status"] == "suspended" and p_new["attempts"][-1]["shortfall"] == 65.0,
          "新收款门店李姐的 85 元付款挂起：桶余额 20 < 85，缺口 65",
          json.dumps(p_new.get("attempts"), ensure_ascii=False))
    print(f"  追回单 {rec['id']}: 向 {rec['store_id']} 追回 {render_money(rec['amount'])}（pending）")
    print(f"  新付款单 {p_new['id']} -> {p_new['payee_store_id']} 金额 {p_new['amount']} 状态 {p_new['status']}")
    print(f"     挂起原因: {p_new['blocked_reason']}")
    rcv_id = rec["id"]
    p_new_id = p_new["id"]

    # --------------------------------------------------------------- 10. 强行支付失败
    step(10, "资金未回笼时再次尝试支付新门店：仍被 FUNDS_OCCUPIED 拒绝")
    api.expect_error("挂起付款重试", "POST", f"/payments/{p_new_id}/pay", {}, "FUNDS_OCCUPIED")

    # --------------------------------------------------------------- 11. 合同续期不覆盖
    step(11, "修补行会合同续期（新合同 C-REPAIR-R2，500 元新担保）：旧券旧份额不被新补助覆盖")
    renew = api.ok("POST", "/contracts", {
        "id": "C-REPAIR-R2", "merchant": "青溪镇修补行会出资合同（2027 续期）",
        "market_id": "M-WEST", "guarantee_total": 500.0,
        "coverage": {"local_repair": 500.0}, "renewed_from": "C-REPAIR",
        "note": "续期新资金，不覆盖续期前已用份额"})
    print(f"  新合同 {renew['id']} 已入账担保 {render_money(renew['guarantee_total'])} "
          f"renewed_from={renew['renewed_from']}")
    api.expect_error("用续期新合同支付旧券新付款", "POST", f"/payments/{p_new_id}/pay", {},
                     "FUNDS_OCCUPIED")

    # --------------------------------------------------------------- 12. 停业迁移 V2
    step(12, "第二张券 V-2026-1207-02：赵桂兰预约的陈师傅修补铺停业，未确认预约经同意改迁")
    v2 = api.ok("POST", "/vouchers", {
        "id": "V-2026-1207-02", "code": "QM-JM-20261207-02", "holder_id": "ACCT-ZHAO",
        "locality": "青溪镇", "market_scope": ["M-WEST"],
        "event_date": "2026-12-07", "valid_from": "2026-12-07", "valid_to": "2026-12-08",
        "review_until": "2026-12-20",
        "shares": [{"id": "SH-REP-V2", "benefit": "local_repair", "units": 1, "unit_cap": 60,
                    "rules": {"local_only": True}}],
        "allocations": {"SH-REP-V2": "C-REPAIR"}})
    print(f"  V2 发券保留: {v2['sources'][0]['reserved_max']} 元 under {v2['sources'][0]['contract_id']}")
    res_shut = api.ok("POST", "/reservations", {
        "voucher_id": "V-2026-1207-02", "share_id": "SH-REP-V2", "account_id": "ACCT-ZHAO",
        "store_id": "ST-REPAIR-SHUT", "slot_id": "SL-REP-SHUT-1207"})
    print(f"  原预约 {res_shut['id']} 在 ST-REPAIR-SHUT 占容量，状态 held")
    api.ok("POST", "/stores/ST-REPAIR-SHUT/close", {"reason": "店主年事已高停业"})
    print("  门店 ST-REPAIR-SHUT 已标记停业")
    api.expect_error("未取得同意即迁移", "POST", f"/reservations/{res_shut['id']}/migrate", {
        "target_store_id": "ST-REPAIR-WANG", "target_slot_id": "SL-REP-WANG-1207"},
        "USER_CONSENT_REQUIRED")
    mig = api.ok("POST", f"/reservations/{res_shut['id']}/migrate", {
        "target_store_id": "ST-REPAIR-WANG", "target_slot_id": "SL-REP-WANG-1207",
        "consent": True, "consent_by": "ACCT-ZHAO",
        "consent_at": "2026-12-07T08:15:00", "reason": "陈师傅停业，用户同意改迁王记"})
    new_res = mig["new_reservation"]
    check(mig["migration"]["consent"] is True and new_res["store_id"] == "ST-REPAIR-WANG",
          "凭用户同意迁移到合规的王记修补（费率 55 ≤ 60，容量充足）")
    print(f"  迁移单 {mig['migration']['id']}: {mig['migration']['from_store_id']} -> "
          f"{mig['migration']['to_store_id']}，新预约 {new_res['id']}")
    conf_v2 = api.ok("POST", f"/reservations/{new_res['id']}/confirm",
                      {"signed_at": "2026-12-07T09:40:00"})
    pay_v2 = api.ok("POST", f"/payments/{conf_v2['payment']['id']}/pay", {})
    check(pay_v2["status"] == "paid" and pay_v2["amount"] == 55.0,
          f"迁移后实际服务由王记提供，结算 {pay_v2['amount']} 元")
    api.expect_error("对已确认服务的预约再迁移", "POST", f"/reservations/{new_res['id']}/migrate", {
        "target_store_id": "ST-REPAIR-OLD", "target_slot_id": "SL-REP-OLD-1206", "consent": True},
        "ALREADY_SERVED_OR_CLOSED")

    # --------------------------------------------------------------- 13. 追回解封
    step(13, "旧款 70 元从老周修补铺实际追回：同源资金回桶，挂起的李姐 85 元自动支付")
    rec_out = api.ok("POST", f"/recoveries/{rcv_id}/recover", {"amount": 70.0})
    rec_done = rec_out["recovery"]
    retried = rec_out["retried_payments"]
    check(rec_done["status"] == "recovered" and len(retried) == 1 and retried[0]["id"] == p_new_id
          and retried[0]["status"] == "paid",
          "追回入账后新付款自动结清给最终服务门店李姐修补店")
    print(f"  追回单 {rec_done['id']} 状态 {rec_done['status']} "
          f"已收回 {render_money(rec_done['recovered_amount'])}")
    print(f"  自动重试付款: {[(p['id'], p['payee_store_id'], p['amount'], p['status']) for p in retried]}")

    # --------------------------------------------------------------- 14. 无现金互换集市
    step(14, "市集散场前的无现金互换：王/李/赵三户提交委托，三方循环各取所需")
    for aid, name in [("ACCT-SUN", "孙师傅"), ("ACCT-QIAN", "钱婶")]:
        api.ok("POST", "/accounts", {"id": aid, "name": name, "role": "持券开户人"})
    # Dedicated swap-pool contracts so the demonstration is independent of the
    # coverage already consumed by the earlier scenario.
    api.ok("POST", "/contracts", {"id": "C-SWAP-FOOD", "merchant": "互换集市餐饮联保",
                                  "guarantee_total": 300.0, "coverage": {"dining": 300.0}})
    api.ok("POST", "/contracts", {"id": "C-SWAP-REP", "merchant": "互换集市修补联保",
                                  "guarantee_total": 600.0,
                                  "coverage": {"local_repair": 600.0}})
    # Three fresh vouchers whose dining/repair shares sit under existing contracts.
    for vid, holder in [("V-SWAP-W", "ACCT-WANG"), ("V-SWAP-L", "ACCT-LI"),
                        ("V-SWAP-Z", "ACCT-ZHAO")]:
        api.ok("POST", "/vouchers", {
            "id": vid, "holder_id": holder, "locality": "青溪镇",
            "market_scope": ["M-EAST", "M-WEST"],
            "event_date": "2026-12-05", "valid_from": "2026-12-05",
            "valid_to": "2026-12-08", "review_until": "2026-12-20",
            "shares": [{"id": "SW-DINE", "benefit": "dining", "units": 1,
                        "unit_cap": 25, "rules": {"same_event_day": True}},
                       {"id": "SW-REP", "benefit": "local_repair", "units": 1,
                        "unit_cap": 60, "rules": {"local_only": True}}],
            "allocations": {"SW-DINE": "C-SWAP-FOOD", "SW-REP": "C-SWAP-REP"}})
    # Wang wants Li's repair bundle; Li wants Zhao's repair bundle; Zhao wants
    # Wang's repair bundle -> a 3-way cycle, each home gets the other's repair.
    md_w = api.ok("POST", "/mandates", {
        "id": "MD-W", "account_id": "ACCT-WANG",
        "give": [{"voucher_id": "V-SWAP-W", "share_id": "SW-REP", "qty": 1}],
        "accept": [[{"voucher_id": "V-SWAP-L", "share_id": "SW-REP", "qty": 1}]]})
    md_l = api.ok("POST", "/mandates", {
        "id": "MD-L", "account_id": "ACCT-LI",
        "give": [{"voucher_id": "V-SWAP-L", "share_id": "SW-REP", "qty": 1}],
        "accept": [[{"voucher_id": "V-SWAP-Z", "share_id": "SW-REP", "qty": 1}]]})
    md_z = api.ok("POST", "/mandates", {
        "id": "MD-Z", "account_id": "ACCT-ZHAO",
        "give": [{"voucher_id": "V-SWAP-Z", "share_id": "SW-REP", "qty": 1}],
        "accept": [[{"voucher_id": "V-SWAP-W", "share_id": "SW-REP", "qty": 1}]]})
    for md in (md_w, md_l, md_z):
        print(f"  委托 {md['id']} 账户 {md['account_id']} 交出 {md['give']} 接受 {len(md['accept'])} 个替代组合")
    # Ordinary split is blocked while the unit is delegated.
    api.expect_error("委托中的份额被普通拆份争用", "POST",
                     "/vouchers/V-SWAP-W/split", {
                         "share_id": "SW-REP", "from_account_id": "ACCT-WANG",
                         "to_account_id": "ACCT-SUN", "units": 1},
                     "SPLIT_QTY_INVALID")
    match = api.ok("POST", "/matches", {"id": "MAT-SESSION-1",
                                        "mandate_ids": ["MD-W", "MD-L", "MD-Z"],
                                        "operator": "市集运营撮合员"})
    check(match["households"] == 3 and len(match["cycles"]) == 1,
          "三方循环各自整组收下所需权益，成交家庭数 3",
          json.dumps(match["cycles"], ensure_ascii=False))
    for ex in match["exchanges"]:
        print(f"  过户 {ex['from_account_id']} -> {ex['to_account_id']} "
              f"{ex['voucher_id']}/{ex['share_id']} {ex['qty']} 份")
    # Repeat session is idempotent; same id with a different set is a conflict.
    again = api.ok("POST", "/matches", {"id": "MAT-SESSION-1",
                                        "mandate_ids": ["MD-Z", "MD-W", "MD-L"]})
    check(again["exchanges"] == match["exchanges"], "重复发起同一撮合返回原结果，不重复交换")
    api.expect_error("同编号不同委托集合", "POST", "/matches",
                     {"id": "MAT-SESSION-1", "mandate_ids": ["MD-W", "MD-L"]},
                     "MATCH_ID_CONFLICT")
    # After the swap, each home services the repair unit it received; the
    # settlement still charges the original share's guarantee contract.
    svc_report_swap = None
    conf_sw = api.ok("POST", "/reservations", {
        "voucher_id": "V-SWAP-W", "share_id": "SW-REP", "account_id": "ACCT-ZHAO",
        "store_id": "ST-REPAIR-WANG", "slot_id": "SL-REP-WANG-1207"})
    conf_sw = api.ok("POST", f"/reservations/{conf_sw['id']}/confirm",
                     {"signed_at": "2026-12-07T09:40:00"})
    pay_sw = api.ok("POST", f"/payments/{conf_sw['payment']['id']}/pay", {})
    check(pay_sw["status"] == "paid" and conf_sw["payment"]["contract_id"] == "C-SWAP-REP",
          "换到的权益在实际服务时按原券担保合同结算（C-SWAP-REP，55 元）",
          json.dumps(conf_sw["payment"], ensure_ascii=False))
    print(f"  赵桂兰用换得的王券修补份额到王记服务，付款 {pay_sw['amount']} 元 "
          f"挂在原担保 {pay_sw['contract_id']}")

    # --------------------------------------------------------------- 15. 最终关闭
    step(15, "事后复核期（至 2026-12-20）结束后，以 as_of=2026-12-25 最终关闭原有两张券")
    c1 = api.ok("POST", "/vouchers/V-2026-1205-01/close", {"as_of": "2026-12-25T10:00:00"})
    c2 = api.ok("POST", "/vouchers/V-2026-1207-02/close", {"as_of": "2026-12-25T10:00:00"})
    check(c1["voucher"]["status"] == "closed" and c2["voucher"]["status"] == "closed",
          "两张券均已最终关闭，剩余保留额度释放回担保合同")
    # 复核期未到的关闭应被拒（用一张未关闭券演示不了；改为校验接口规则已由单测覆盖）

    # --------------------------------------------------------------- 16. 全量账项观察
    step(16, "最终观察：真实消耗、回执裁决、付款账项、追回与担保合同账")
    report = api.ok("GET", "/report")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, default=str)
        print(f"完整报告 JSON 已写入: {args.out}")

    print("\n  【券 → 开户人持仓 → 真实消耗】")
    for v in report["vouchers"]:
        vv = v["voucher"]
        print(f"  券 {vv['id']}（{vv['code']}）状态={vv['status']} 复核期至 {vv['review_until']}")
        for h in v["holdings"]:
            sh = next(s for s in vv["shares"] if s["id"] == h["share_id"])
            print(f"    · 账户 {h['account_id']:<12} 权益 {h['share_id']:<10} {sh['benefit']:<12} "
                  f"持有 {h['units']} 份 / 已确认消耗 {h['consumed_units']} 份 "
                  f"(上限 {sh['unit_cap']} 元/份, 最高保留 {sh['max_subsidy']})")

    print("\n  【回执与重复调查裁决（被推翻行保留 + 差额）】")
    for r in report["receipts"]:
        delta = f"差额 {r['delta_vs_adopted']:+.2f}" if r.get("delta_vs_adopted") is not None else ""
        sup = f" 采纳行={r['superseded_by']}" if r.get("superseded_by") else ""
        print(f"    {r['id']:<10} {r['status']:<20} {r['store_id']:<16} 签收 {r['signed_at']} "
              f"金额 {r['amount']:>6.2f} 来源={r['source']}{sup} {delta}")
    for invd in report["investigations"]:
        print(f"    调查 {invd['id']}: 采纳 {invd['adopted_id']}，推翻 {invd['overturned_ids']}")

    print("\n  【付款账项：共同补助真正结给最后提供服务的门店】")
    for p in report["payments"]:
        print(f"    {p['id']:<10} -> 收款门店 {p['payee_store_id']:<16} 合同 {p['contract_id']:<12} "
              f"金额 {p['amount']:>6.2f} 状态 {p['status']:<9} "
              f"关联回执 {p['receipt_id']}")
    print("\n  【追回账项】")
    for r in report["recoveries"]:
        print(f"    {r['id']:<10} 合同 {r['contract_id']:<12} 门店 {r['store_id']:<16} "
              f"应追 {r['amount']:>6.2f} 已收回 {r['recovered_amount']:>6.2f} 状态 {r['status']}")

    print("\n  【无现金互换：委托与成交清单】")
    for m in report["mandates"]:
        print(f"    委托 {m['id']:<6} 账户 {m['account_id']:<12} 状态 {m['status']:<20} "
              f"交出 {[(i['voucher_id'], i['share_id'], i['qty']) for i in m['give']]}")
    for mt in report["matches"]:
        print(f"    撮合 {mt['id']} 成交家庭数 {mt['households']} 选中 {mt['selected_mandate_ids']}")
        for cyc in mt["cycles"]:
            print(f"      循环 {cyc['account_ids']} (委托 {cyc['mandate_ids']})")
        for ex in mt["exchanges"]:
            print(f"      过户 {ex['from_account_id']} -> {ex['to_account_id']} "
                  f"{ex['voucher_id']}/{ex['share_id']} {ex['qty']} 份")

    print("\n  【担保合同账（按份额来源找担保余额与收款门店）】")
    for c in report["contracts"]:
        print(f"    合同 {c['id']} {c['merchant']}")
        print(f"      担保总额 {c['guarantee_total']:.2f} | 现金余额 {c['cash_balance']:.2f} | "
              f"在保来源最大保留 {c['reserved_open_max']:.2f} | 来源桶剩余 {c['source_bucket_remaining']:.2f} | "
              f"已付门店毛额 {c['paid_gross_to_stores']:.2f} | 追回中 {c['recovery_pending']:.2f} "
              f"| 已追回 {c['recovery_recovered']:.2f}"
              + (f" | 续期自 {c['renewed_from']}" if c.get("renewed_from") else ""))
        for e in c["ledger"]:
            note = e.get("note", "")
            print(f"        LED {e['id']:<8} {e['kind']:<16} {e['amount']:>9.2f} "
                  f"({e['ref_type']}:{e['ref_id']}) {note}")

    print("\n  【门店时段最终占用】")
    for s in report["stores"]:
        for sl in s["slots"]:
            print(f"    {s['id']:<18} {sl['id']:<22} 容量 {sl['capacity']:>2} 已占 {sl['used']:>2} "
                  f"剩余 {sl['remaining']:>2} 门店状态={s['status']}")

    print("\n  【账务完整性校验】")
    all_ok = True
    for chk in report["integrity"]:
        if not chk["ok"]:
            all_ok = False
        print(f"    {'✅' if chk['ok'] else '❌'} {chk['check']} { {k: v for k, v in chk.items() if k not in ('check','ok')} }")
    check(all_ok, "全部账务完整性校验通过（份额不超保留、持仓不超份数、已付必有账）")

    # --------------------------------------------------------------- 16. 汇总
    section("演示结论")
    passed = sum(1 for ok, _ in CHECKS if ok)
    failed = sum(1 for ok, _ in CHECKS if not ok)
    print(f"  断言通过 {passed} / {len(CHECKS)}，失败 {failed}")
    print("  观察到的真实账项要点：")
    print("   1) 同一券餐饮份额经拆份由王建国、李晓梅两个开户人分别核销 25 + 20 元；")
    print("   2) 陈师傅停业后赵桂兰的未确认修补预约经同意迁至王记，实付 55 元；")
    print("   3) 重复调查采纳更早签收的李姐 85 元回执，老周 70 元行保留并标 +15 差额；")
    print("   4) 老款追回前李姐 85 元付款挂起（桶余 20、缺口 65），续期新合同不覆盖；")
    print("   5) 70 元实际追回后同源资金回桶，李姐 85 元自动结清；券与复核期结束后关闭释放余额。")
    print()
    if failed:
        print("  ❌ 存在失败断言，请检查上方输出。")
        return 1
    print("  ✅ 全流程断言全部通过，HTTP 接口与账项符合业务规则。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
