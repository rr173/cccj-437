# 乡镇跨场联名券 · 共同补助结算服务

用 Python 标准库实现的可复跑 HTTP 服务：多个乡镇市集发行跨场联名券，持券人可在门店核销部分权益获得真实服务，也可把未用份额拆给不同家人；服务把**共同补助按份额来源真正结给最后提供服务的门店**，并完整覆盖容量占用、合规闸门、停业改迁、重复服务调查更正、担保合同保留与追回挂起等规则。另提供**应收补贴垫款**：修补店在出资方结算前先拿到垫款方自己的资金进货，补贴实际支付时按垫款本金先还垫款方、余额付门店，核销更正后按实际收款人分别追索。

- 语言/依赖：Python 3.11，**仅标准库**（`http.server` + `json`），无需 `pip install`
- 持久化：`data/state.json`（原子写入，重启可加载；`--reset` 一键复跑）
- 测试：`python3 -m unittest discover -s tests`（50 个用例：原有 35 + 应收补贴垫款 15，含 HTTP 冒烟）
- 端到端剧本：`bash scripts/run_demo.sh`（自动起服务、跑全流程、输出断言与账项）

## 快速开始

```bash
# 方式一：一键复跑完整 HTTP 剧本（推荐，自动重置 data/state.json）
bash scripts/run_demo.sh            # 默认端口 8000，可用 bash scripts/run_demo.sh 8011

# 方式二：手动起服务 + 自行调用
python3 -m voucher_service.server --host 127.0.0.1 --port 8000 \
    --data-dir /workspace/data --reset
# 另一个终端：
python3 -m voucher_service.demo_client --base-url http://127.0.0.1:8000 \
    --out /workspace/data/final_report.json

# 查看接口目录
curl -s http://127.0.0.1:8000/ | python3 -m json.tool
# 全量观察（券/回执/付款/追回/合同账/容量/完整性校验）
curl -s http://127.0.0.1:8000/report | python3 -m json.tool
```

`run_demo.sh` 的完整中文观察记录保存在 **`/workspace/demo_output.txt`**，结构化全量账项在 **`/workspace/data/final_report.json`**，服务日志在 `data/server.log`。

## 业务规则与实现位置

| 需求 | 实现 |
|---|---|
| 每份券附若干可组合权益（当天餐饮、限当地修补） | 券内 `shares[]`，权益带 `units`、`unit_cap`、`rules`（`same_event_day` / `local_only`） |
| 发券时在对应出资合同下**全额保留最高可用补助** | `engine.issue_voucher` 计划/提交两阶段；每份额建 `ShareSource` 桶 `reserved_max = units × unit_cap`，合同按 `coverage[benefit]` 校验累计保留 |
| 核销满足时间地点、券约束、容量、时段费率 | `rules.evaluate_compliance` 单一闸门：市集范围、券有效期、当天规则、当地规则、签收时间窗、费率 ≤ 份额上限；`check_capacity` 校验时段容量 |
| 门店费率超过份额上限即不合规 | 错误码 `RATE_EXCEEDS_SHARE_CAP`（剧本中 ST-LUXE 费率 30 > 上限 25 被拒） |
| 跨店预约只占容量，确认才消耗 | `reservations` 状态 `held→confirmed`；`held/confirmed` 计数容量；确认时才增加 `holding.consumed_units` 并生成 `charge` + `payment` |
| 停业门店未确认预约经用户同意改迁；已服务消耗不释放 | `POST /reservations/{id}/migrate`：要求原门店 `closed`、`consent=true`、目标合规且有容量；旧预约置 `migrated` 释放容量；`confirmed` 预约迁移报 `ALREADY_SERVED_OR_CLOSED` |
| 重复服务调查：只采纳最先签收且符合当时券合同的回执；推翻行保留并标差额 | `engine.investigate`：用回执快照费率与签收时间重放合规检查，取 `signed_at` 最早的合规回执；其余置 `overturned`、写 `delta_vs_adopted = 采纳额 − 推翻额`，旧 charge 置 `reversed`（保留），旧付款已付则生成 `recovery` |
| 一次补报不得挤掉另一持券人已确认服务 | 调查前做配额预演：按本调查将冲销的行回退持仓消耗后再计入采纳行；超持仓份数即 `QUOTA_CONFLICT_DISPLACEMENT` 且**整单不写状态**；调查只触碰配对回执（测试 `test_supplementary_report_cannot_displace_other_holder`） |
| 按份额来源找担保余额与收款门店；多份合同按各自担保权益份额计 | 每个 share 映射不可变 `source_id → contract_id`；付款单带 `source_id/contract_id/payee_store_id`；拆份、门店迁移都不改写来源 |
| 额度保留到券及事后复核期最终关闭；已付/应收追回款实际收回前仍占资金 | 来源桶余额 `reserved_max + topup + recovered − paid_out`；推翻的已付款仍计入 `paid_out`，追回只有**实际入账**才增加 `recovered`；`POST /vouchers/{id}/close` 要求 `as_of ≥ review_until` 且无 held 预约/未结付款，关闭后才写 `RESERVE_RELEASE` |
| 更正后新收款门店需付款但保留资金被旧行占用：实耗照记、新付款挂起，待旧款追回或同源新资金到账 | 采纳回执照常生成有效 `charge` 与 `payment`；桶余额不足时付款单 `suspended`（带 `shortfall`）；`POST /recoveries/{id}/recover` 或 `POST /contracts/{cid}/funding`（带 `source_id`）后自动重试挂起单 |
| 迁移持券人/履约门店不转移担保责任；合同续期新补助不覆盖旧已用份额 | 拆份只新建/调整 `holding`；续期 `POST /contracts` 带 `renewed_from` 生成**独立新合同池**，旧份额来源仍指向旧合同；剧本中续期 500 元后旧付款仍 `FUNDS_OCCUPIED` |
| **无现金互换集市**：持券人提交整组交出 + 多个整组收下组合；撮合选最大成交家庭数、并列取委托编号字典序最小 | `engine.create_mandate` / `withdraw_mandate` / `run_match`；`_select_swap_cycles` 对 2–5 户循环做不相争选择（SCC 界 + 分支定界） |
| 待成交委托占用的份额不能被拆份/预约/确认争用，也不重复委托 | `engine._disposable_units` 统一扣减 `consumed + held 预约 + 其他待成交委托`；`split`/`reserve`/`confirm`/`create_mandate` 均据此校验 |
| 一场撮合最多 20 份、未知编号报错、已撤回/成交跳过；唯一编号幂等、同号不同集合冲突 | `run_match`：`TOO_MANY_MANDATES` / `NotFound` / `MATCH_ID_CONFLICT`，再次同号同集合返回原结果 |
| 实际服务优先：调查成立后若使已委托份额不足，按受理顺序从后到前撤销未成交委托 | `engine._enforce_mandate_deliverability` 在 `investigate` 末尾执行；已完成交换不倒退、held 预约容量保留 |
| 存在待成交委托的券不能最终关账；互换不产生核销/付款 | `close_voucher` 抛 `OPEN_MANDATES`；互换只调整 `holdings`，换得权益在服务时按**原券份额来源**结算 |
| **应收补贴垫款**：登记垫款方及其自有资金到账，按整数分记账 | `advance_engine.py` 的 `create_lender` / `fund_lender`；垫款方现金另立 `lender_id` 台账（`FUNDING_IN` / `ADVANCE_OUT` / `RECOUP_IN` / `RECOVERY_RETURN_OUT` / `STORE_REPAY_IN`），与出资合同账分开 |
| 门店提交垫款单，指定垫款方，列出本店一笔或多笔待付补贴及每笔拟垫金额，可用部分金额 | `create_advance`：`items[]` 每行 `payment_id` + `amount_cents`；只接受本店 `payable`/`suspended` 且计费仍有效的补贴 |
| 仍有效但因同源资金不足挂起的补贴也可垫款 | `advance_engine` 接受 `suspended` 订单；垫款后仍按原“足额才能支付”规则，挂起时不视为已收回本金 |
| 同一笔补贴可由不同垫款方分担；待收回本金合计不超过补贴金额 | 每行校验 `payment_advance_outstanding_cents ≤ 补贴金额`，并按份额来源累计 `source_outstanding_cents ≤ reserved_max` |
| 整单必须有足够垫款方余额且每笔符合条件才受理；受理即扣款并记门店实收 | `create_advance` 计划阶段全量校验，任一失败整单不写状态；成功后 `ADVANCE_OUT` 并写入门店实收 `advance_receipts` |
| 原系统实际支付补贴时按垫款本金分别付垫款方，余额付履约门店 | `settle_payment_with_advances`：整笔补贴须可足额支付（否则挂起），之后按受理顺序逐行 `RECOUP_IN` 给垫款方、余额 `store` 给门店；`pay_payment`/自动重试同路复用 |
| 一次支付可查每笔实际收款金额、收款人及所结清垫款明细 | `GET /payments/{pid}/receipt`；`payment_receipts` 记 `entries[]`（`recoup`/`store` + 收款人 + `advance_line_id`） |
| 推翻未支付补贴：门店立即欠各垫款方；新采纳回执不承接原垫款 | `overturn_payment` 未付路径：订单置 `void`，逐行生成门店欠款 `store_dues`（`overturned_unpaid`）；新采纳回执生成的新付款不带垫款 |
| 推翻已支付补贴：按当时实际收款明细分别追回，可分次，各收款人只返还自己收到的 | 已付路径按 `payment_receipts.entries` 分别生成 `recoveries`（lender / store）；`recover` 可 `amount` 分次 |
| 每实际从垫款方追回一笔才产生同额门店欠垫款方款项；追门店尾款不产生垫款欠款 | `apply_lender_recovery` 在实收回款时生成等额 `store_dues`；门店尾款追回只补回来来源、不建欠款 |
| 垫款方返还从自己的可用资金支出；只有实际追回的钱才补回原担保来源 | `apply_lender_recovery` 校验并扣减垫款方余额；两类追回均在实际 `recover` 时才 `RECOVERY_IN` 增加来源 `recovered` |
| 门店实际偿还金额回到对应垫款方资金，可分次、按原垫款明细入账 | `create_store_repayment` 按最早未偿 `store_dues` → 原 `advance_line_id` 分摊，`STORE_REPAY_IN` 增加垫款方现金 |
| 新现金操作用业务编号去重；重送返回原结果，同号变更报冲突 | `biz_id` + `canonical` 指纹；`BIZ_ID_CONFLICT`（垫款方资金/垫款单/补贴支付/门店偿还各一） |
| 支付、垫款和调查交错按受理顺序生效；失败垫款单不留部分入账 | 全部操作在 `state.lock` 内先校验后写入；失败单在写状态前抛出，测试断言快照完全不变 |
| 金额用整数分；旧数据可直接使用，垫款之前已付补贴按原实收人处理 | 新接口 `*_cents` 一律整数分（`parse_cents` 拒绝小数分/布尔）；旧 float 记录经 `to_cents`/`from_cents` 桥接；已付旧付款不允许垫款、推翻仍按原收款门店追回 |

## 账务模型（来源桶 + 合同现金账）

- **合同账（contract ledger）**：现金类分录 `GUARANTEE(+)`、`TOPUP(+)`、`RECOVERY_IN(+)`、`PAY(−)`；`RESERVE` / `RESERVE_RELEASE` 只是额度占用/释放备忘，不计现金余额。
- **份额来源桶（ShareSource）**：发券时按最高补助全额保留；每笔已付付款借记桶；推翻旧行的已付款在追回实际到账前持续占用桶；追回款或指定同源追加资金贷记桶。
- 付款可行性：`桶余额 ≥ 付款金额`。因此更正场景中 `90 保留 − 70 旧行已付 = 20`，新回执 85 元只能挂起（缺口 65）；追回 70 后桶恢复为 90，85 元自动结清，桶余 5 于关券时释放。

剧本终态（`demo_output.txt` / `final_report.json`，全部完整性校验 ✅）：

| 合同 | 担保额 | 现金余额 | 已付门店毛额 | 已追回 | 说明 |
|---|---:|---:|---:|---:|---|
| C-FOOD（餐饮联保） | 120 | 75 | 45（面馆 20 + 食堂 25） | 0 | 餐饮两份拆给王/李各核销一份 |
| C-REPAIR（修补行会） | 300 | 160 | 210（老周 70 + 李姐 85 + 王记 55） | 70 | 重复更正：老周 70 追回后结给最终服务的李姐 85 |
| C-REPAIR-R2（2027 续期） | 500 | 500 | 0 | 0 | 续期新资金，不覆盖旧券份额 |

## HTTP 接口（JSON）

所有写接口接受 JSON body；错误返回 `{"error":{"code","message","details"}}` 与对应 4xx/5xx。

```
GET  /                                  接口目录
GET  /health                            健康与集合计数
GET  /report                            全量观察报告（含合同摘要、容量、完整性校验）
GET  /state                             原始持久化状态
GET  /ledger                            合同分录

POST /accounts                          {id,name,role}
POST /markets                           {id,name,locality}
POST /stores                            {id,name,market_id,category,local_zone,slots:[{id,date,start,end,capacity,rates}]}
POST /stores/{sid}/close                {reason}

POST /contracts                         {id,merchant,guarantee_total,coverage:{benefit:amount},renewed_from?}
GET  /contracts                         合同摘要（含台账与占用）
GET  /contracts/{cid}
POST /contracts/{cid}/funding           {amount,source_id?,note}   # 同源新增资金，可自动冲挂起

POST /vouchers                          发券（见下方示例）
GET  /vouchers                          券汇总
GET  /vouchers/{vid}
POST /vouchers/{vid}/split              {share_id,from_account_id,to_account_id,units,note?}
POST /vouchers/{vid}/close              {as_of}                    # 需晚于 review_until

POST /reservations                      {voucher_id,share_id,account_id|holding_id,store_id,slot_id,qty?}
GET  /reservations
POST /reservations/{rid}/confirm       {signed_at}
POST /reservations/{rid}/cancel
POST /reservations/{rid}/migrate       {target_store_id,target_slot_id,consent:true,consent_by?}

POST /receipts                          补报回执 {voucher_id,share_id,account_id,store_id,slot_id,signed_at,qty?}
GET  /receipts
POST /investigations                    {receipt_ids:[...],operator?}  # 重复调查裁决
GET  /investigations

POST /mandates                          {id?,account_id,give:[{voucher_id,share_id,qty}],accept:[[...]]}
GET  /mandates
GET  /mandates/{mid}
POST /mandates/{mid}/withdraw           # 成交前撤回，恢复可处分份额
POST /matches                           {id,mandate_ids:[...],operator?}  # 启动一场撮合（≤20）
GET  /matches
GET  /matches/{id}                      # 可重新查询的成交清单

GET  /payments
POST /payments/{pid}/pay                # 资金不足返回 409 FUNDS_OCCUPIED，付款单转 suspended
GET  /recoveries
POST /recoveries/{rid}/recover          {amount?}                   # 实际追回，自动重试挂起付款

# 应收补贴垫款（金额一律整数分，现金操作支持 biz_id 去重）
POST /lenders                           {id,name}
GET  /lenders                          垫款方汇总（余额/垫出/收回/门店欠款）
GET  /lenders/{lid}
POST /lenders/{lid}/funding             {amount_cents,biz_id?,note}
POST /advances                          {store_id,lender_id,biz_id?,items:[{payment_id,amount_cents}]}
GET  /advances
GET  /advances/{aid}
GET  /stores/{sid}/payment-orders       # 该店仍可垫款的补贴（payable/suspended，含剩余可垫额）
POST /payments/{pid}/receive            {biz_id?}   # 原系统实际支付：先还本金后余额付门店，返回支付回执
GET  /payments/{pid}/receipt            # 逐笔实际收款、收款人及所结清垫款明细
GET  /payment-receipts
POST /store-repayments                  {store_id,lender_id,amount_cents,biz_id?,advance_id?}
GET  /store-dues                        # 门店欠各垫款方本金 + 偿还记录
```

发券示例：

```json
{
  "id": "V-2026-1205-01", "holder_id": "ACCT-WANG",
  "locality": "青溪镇", "market_scope": ["M-EAST", "M-WEST"],
  "event_date": "2026-12-05",
  "valid_from": "2026-12-05", "valid_to": "2026-12-08",
  "review_until": "2026-12-20",
  "shares": [
    {"id": "SH-DINE", "benefit": "dining", "units": 2, "unit_cap": 25,
     "rules": {"same_event_day": true}},
    {"id": "SH-REP", "benefit": "local_repair", "units": 1, "unit_cap": 90,
     "rules": {"local_only": true}}
  ],
  "allocations": {"SH-DINE": "C-FOOD", "SH-REP": "C-REPAIR"}
}
```

互换委托与撮合示例：

```json
POST /mandates
{
  "id": "MD-W", "account_id": "ACCT-WANG",
  "give":   [{"voucher_id": "V-A", "share_id": "SH-REP", "qty": 1}],
  "accept": [
    [{"voucher_id": "V-B", "share_id": "SH-REP", "qty": 1}],
    [{"voucher_id": "V-C", "share_id": "SH-REP", "qty": 1}]
  ]
}
```

`give` 为一整组交出的券份（券号 + 权益号 + 数量，同券同权益自动合并）；`accept`
为一个或多个整组替代组合，成交后收到的组合与交出组合逐份（券号、权益号、数量）相等。
提交即视为同意按任一组合成交；`POST /matches` 只在 2–5 户的合法循环中挑选互不争用、
成交家庭数最多、并列取委托编号列表字典序最小者，一次过户并写入可查询的成交清单。

垫款示例（金额一律整数分；两家垫款方分担同一笔 55 元补贴）：

```json
POST /lenders                     {"id": "LEND-A", "name": "甲垫款方"}
POST /lenders/LEND-A/funding      {"amount_cents": 10000, "biz_id": "FUND-A"}
POST /advances
{
  "store_id": "ST-REPAIR-WANG", "lender_id": "LEND-A", "biz_id": "ADV-A",
  "items": [{"payment_id": "PAY-0007", "amount_cents": 2000}]
}
POST /advances                    {"store_id": "ST-REPAIR-WANG", "lender_id": "LEND-B",
                                   "items": [{"payment_id": "PAY-0007", "amount_cents": 1500}]}
POST /payments/PAY-0007/receive   {"biz_id": "PAY-ADV-1"}
# -> 回执 entries: recoup LEND-A 2000 分、recoup LEND-B 1500 分、store ST-REPAIR-WANG 2000 分
```

## 目录结构

```
voucher_service/
  errors.py          业务错误码与 HTTP 状态映射
  state.py          JSON 持久化、原子写、ID 序列、线程锁
  rules.py          合规闸门、容量、来源桶/合同账与汇总
  engine.py         VoucherService：券生命周期、付款、调查、追回与报告
  advance.py        垫款纯规则：整数分转换、垫款行未结本金、垫款方现金台账
  advance_engine.py AdvanceOps mixin：垫款方/垫款单/补贴支付回执/门店欠款与偿还
  seed.py           确定性参考数据（3 市集 / 8 门店时段 / 2 出资合同）
  server.py         stdlib HTTP 路由与服务入口（python -m voucher_service.server）
  demo_client.py     纯 HTTP 全流程剧本（含无现金互换集市与应收补贴垫款）+ 33 项断言 + 中文账项输出
tests/test_engine.py 16 个 unittest（规则、更正、挂起/追回/追加、迁移、防挤占、HTTP 冒烟）
tests/test_swap_market.py 19 个 unittest（三方循环、贪心损失、字典序、份额争用、服务优先撤销、持久化、互换后原担保结算）
tests/test_advance_lending.py 15 个 unittest（垫款方资金、分担/部分金额/上限、挂起补贴垫款、支付先还本金、
                              付款后/未付款推翻的分别追索、门店分次偿还、业务编号去重与整单原子性、旧数据兼容、HTTP）
scripts/run_demo.sh  重置→起服→剧本→关停，输出 demo_output.txt
scripts/run_tests.sh 跑测试
data/                state.json / final_report.json / server.log（运行产物）
demo_output.txt      最近一次一键演示的完整观察记录
```

## 测试覆盖的关键场景

- 发券全额保留、合同担保份额超限拒绝、拆份守恒且来源合同不变
- 费率超上限 / 非当天餐饮 / 非当地修补 / 市集超范围 / 签收时间窗 / 容量超限
- 预约占容、取消释放、确认消耗、重复确认拒绝
- 停业迁移：同意闸门、容量转移、确认后不可迁移、停业门店不可确认
- 重复更正：最早合规签收采纳、推翻行保留与 +15 差额、追回单、85 元挂起（缺口 65）、
  追回自动支付、续期合同不覆盖、同源追加资金（65 元）解锁、复核期前不可关券
- 补报超配额被整单拒绝且状态不变（不挤掉他人已确认服务）
- 应收补贴垫款：垫款方资金入账与去重、两家垫款方分担同一补贴、部分金额垫款、待收回本金不超补贴、
  挂起补贴也可垫款、支付时先还本金余额付门店、付款后按实际收款人分别分次追回、未付款推翻门店即欠款、
  门店分次偿还按原垫款明细入账、失败垫款单整单不留痕、旧数据与整数分兼容、HTTP 接口冒烟
- HTTP 接口冒烟 + 状态重启加载
