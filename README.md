# 乡镇跨场联名券 · 共同补助结算服务

用 Python 标准库实现的可复跑 HTTP 服务：多个乡镇市集发行跨场联名券，持券人可在门店核销部分权益获得真实服务，也可把未用份额拆给不同家人；服务把**共同补助按份额来源真正结给最后提供服务的门店**，并完整覆盖容量占用、合规闸门、停业改迁、重复服务调查更正、担保合同保留与追回挂起等规则。另提供**应收补贴垫款**：修补店在出资方结算前先拿到垫款方自己的资金进货，补贴实际支付时按垫款本金先还垫款方、余额付门店，核销更正后按实际收款人分别追索。

本次新增**移动工具箱调度**：运营按营业日登记箱号/类型/起始门店/最早可出发时间与门店间有向行车分钟数，服务在接单、停业改迁、登记独立借用与确认核销时做整日可行排程——台位有余但箱子赶不到就拒单；同类箱可互换，未确认预约可自动换箱；独立借用与确认时上报的实际箱号/时段一经固定即不可再被重排；回执调查只更正账项、绝不挪动实际用过的箱子。

- 语言/依赖：Python 3.11，**仅标准库**（`http.server` + `json`），无需 `pip install`
- 持久化：`data/state.json`（原子写入，重启可加载；`--reset` 一键复跑）；工具箱数据随同一状态文件按营业日持久化
- 测试：`python3 -m unittest discover -s tests`（63 个用例：原有 50 + 工具箱调度 13，含 HTTP 冒烟与并发）
- 端到端剧本：`bash scripts/run_demo.sh`（自动起服务、跑全流程、输出断言与账项）
- 工具箱专项剧本：`bash scripts/run_toolbox_demo.sh`（独立 `data-toolbox/` 目录，23 项断言，输出 `toolbox_demo_output.txt`）

## 快速开始

```bash
# 方式一：一键复跑完整 HTTP 剧本（推荐，自动重置 data/state.json）
bash scripts/run_demo.sh            # 默认端口 8000，可用 bash scripts/run_demo.sh 8011

# 方式一·补：工具箱调度专项剧本（独立 data-toolbox/，端口 8013，23 项断言）
bash scripts/run_toolbox_demo.sh          # 可用 bash scripts/run_toolbox_demo.sh 8014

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
| **按营业日盘点工具箱**：登记箱号、类型、起始门店、最早可出发时间；各日独立盘点 | `POST /toolbox-days`（批量）或 `POST /toolboxes`；行存 `toolbox_inventory`，键为 `(date, box_id)`，同日重登记为 upsert 并先做整日可行性预检 |
| **门店间有向行车分钟**，允许等候与经其他门店中转；无可达线路不能跨店 | `POST /toolbox-travel-times`（单条或 `edges[]` 批量，亦接受 `travel_matrix`）；`toolbox.TravelGraph` 用 Floyd-Warshall 求有向最短路并重建路径，本店到本店为 0 |
| **时段声明设备要求**：slot 上加 `toolbox_type`（兼容 `tool_type/equipment_type/device_type`）；每预约一份权益需一只同类型箱在整个时段留在该店 | 预约 qty 展开为 qty 个箱需求；`toolbox.solve_schedule` 做完整 MRV 回溯：每箱链上相邻占用须满足 `前段结束 + 最短路行车 ≤ 后段开始`，首段须 `最早出发 + 行车 ≤ 时段开始`（提前或恰好到达允许） |
| **接单 / 停业改迁 / 登记独立借用时，办理后的全部占用要能由当日工具箱完成** | `reserve` 过 `gate_reserve_toolbox`；`migrate` 按“旧需求释放 + 新需求占用”整体过 `gate_migrate_toolbox`，失败时旧预约与原占用快照不变；`register_toolbox_borrow` 过整日求解；不可行抛 `TOOLBOX_SCHEDULE_INFEASIBLE`（422）且不写任何状态 |
| 同类箱可互换；已有预约与独立借用要同时兑现，必要时给未确认预约换箱 | held 预约只产生**柔性需求**，每次办理都基于全部承诺重算确定性方案；独立借用与已确认箱为**固定需求**；测试 `test_fixed_borrow_reassigns_held_reservation_to_unfixed_box_then_confirm` 验证 TB-A 被借用锁定后预约自动换到尚未固定的 TB-B |
| **独立借用不用券**：指定具体箱号、门店、占用时段，锁定箱号，不占券份额与门店台位容量 | `POST /toolbox-borrows` 写 `toolbox_borrows`（固定钉死 `toolbox_id`）；`POST /toolbox-borrows/{id}/cancel` 释放；容量闸门只数 `reservations`，与借用无关 |
| **确认有设备要求的服务必须报实际箱号**（qty>1 用 `toolbox_ids`）；这些箱号与其余承诺同排可行才生成核销和补贴 | `confirm_reservation` 在写回执/charge/payment 前过 `gate_confirm_toolbox`；缺箱号 `TOOLBOX_ID_REQUIRED`、未登记 `TOOLBOX_NOT_REGISTERED`、类型不符 `TOOLBOX_TYPE_MISMATCH`、排不下 `TOOLBOX_SCHEDULE_INFEASIBLE`；成功后预约/回执落 `toolbox_ids` 与 `toolbox_fixed_at` |
| **实际用过的箱号和时段随确认固定**；回执调查可更正核销账项，但不能把该箱该时段重排给别人；补报回执本身不新增箱占用 | 调度需求实时派生自“active 借用 + held 柔性预约 + 带 `toolbox_ids` 的 confirmed 固定预约”；调查采纳的补报合成预约打 `toolbox_exempt=True`；旧确认固定段在回执被推翻后仍参与排程，重叠借用被拒（见 `InvestigationToolboxTests`） |
| **未配置设备要求的时段继续按原规则办理** | `slot_toolbox_type(slot)` 为空时所有工具箱闸门直接 no-op；原有 50 个测试与 33 项 HTTP 剧本断言全部不变通过 |
| **查询安排并看出哪些箱号已固定**：各箱按时间的占用门店、时段和对应预约/借用 | `GET /toolbox-schedule?date=`（别名 `/toolbox-plan`、`/toolbox-arrangements`）、`GET /toolbox-days/{date}`、`GET /toolboxes`、`GET /travel-times`、`GET /toolbox-borrows`；每段带 `ref_type/ref_id/earliest_arrival/route/slack/fixed`，箱级 `is_fixed` 与顶层 `fixed_box_ids` |
| **并发只接受能同时兑现的承诺；失败不留占用或核销；重启后承诺仍有效** | 所有写操作在 `state.lock`（RLock；ThreadingHTTPServer 下并发请求串行化）内先求解后写入、原子 save；新测试含 8 并发同箱借用仅 1 成功、临时目录重启后方案与固定保持 |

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

# 移动工具箱调度（所有排程按 ?date=YYYY-MM-DD 的营业日独立计算）
GET  /toolbox-days                      # 各营业日盘点数/箱型/固定箱号/安排是否可行
POST /toolbox-days                      # 批量登记当日 {date, boxes:[...], travel:[...]}（整日预检，原子写入）
GET  /toolbox-days/{date}               # 当日盘点 + 行车时间 + 借用 + 每箱时间线安排
POST /toolboxes                         # 登记/更新一只箱 {date,box_id,type,start_store_id,earliest_departure}
GET  /toolboxes?date=                    # 当日箱盘点行
POST /toolbox-travel-times              # 登记有向行车 {date,from_store_id,to_store_id,minutes} 或 {date,edges:[...]}
GET  /travel-times?date=
POST /toolbox-borrows                   # 独立借用 {id?,date,toolbox_id,store_id,start:"HH:MM",end:"HH:MM",note?}
GET  /toolbox-borrows?date=
POST /toolbox-borrows/{bid}/cancel      # 取消独立借用、释放箱号锁定
GET  /toolbox-schedule?date=            # 每只箱子按时间的占用段（门店/时段/预约或借用/到达/路径/是否固定）
GET  /toolbox-plan?date=                # /toolbox-schedule 别名（另有 /toolbox-arrangements）
```

时段要启用工具箱要求，在门店时段上加 `toolbox_type`（其余合规/容量规则不变）：

```json
{ "id": "SL-REP-OLD-1206", "date": "2026-12-06", "start": "09:00", "end": "11:00",
  "capacity": 8, "rates": {"local_repair": 70.0}, "toolbox_type": "KIT-R" }
```

工具箱调度最小剧本（与 `scripts/run_toolbox_demo.sh` 一致）：

```bash
# 1) 当日盘点：TB-01 是唯一 KIT-R 箱，08:00 从大本营 ST-BASE 出发；
#    BASE→服务店 ST-SVC 行车 90 分钟 -> 最早 09:30 到，赶不上 09:00 时段
curl -s -X POST localhost:8000/toolbox-days -H 'Content-Type: application/json' -d '{
  "date": "2026-12-06",
  "boxes": [{"id": "TB-01", "type": "KIT-R", "start_store_id": "ST-BASE", "earliest_departure": "08:00"}],
  "travel": [{"from_store_id": "ST-BASE", "to_store_id": "ST-SVC", "minutes": 90}]}'
# 2) 预约（台位 capacity=8 仍有空）-> 422 TOOLBOX_SCHEDULE_INFEASIBLE，无预约留下
curl -s -X POST localhost:8000/reservations -H 'Content-Type: application/json' -d '{
  "voucher_id":"V1","share_id":"SH-REP","account_id":"ACCT-WANG",
  "store_id":"ST-SVC","slot_id":"SL-REP-1206"}'
# 3) 行车更正为 45 分钟（08:45 可达）-> 预约受理，GET /toolbox-schedule 可见 TB-01 计划段
curl -s -X POST localhost:8000/toolbox-travel-times -H 'Content-Type: application/json' -d '{
  "date":"2026-12-06","from_store_id":"ST-BASE","to_store_id":"ST-SVC","minutes":45}'
# 4) 第二只同类箱 TB-02 就在服务店；独立借用锁定 TB-01 -> 预约自动换计划到未固定的 TB-02
curl -s -X POST localhost:8000/toolboxes -H 'Content-Type: application/json' -d '{
  "date":"2026-12-06","box_id":"TB-02","type":"KIT-R","start_store_id":"ST-SVC","earliest_departure":"08:00"}'
curl -s -X POST localhost:8000/toolbox-borrows -H 'Content-Type: application/json' -d '{
  "date":"2026-12-06","toolbox_id":"TB-01","store_id":"ST-SVC","start":"09:00","end":"11:00"}'
# 5) 确认必须报实际箱号：报被锁的 TB-01 会整单拒绝；报 TB-02 才生成核销与补贴并固定箱号时段
curl -s -X POST localhost:8000/reservations/RES-0001/confirm -H 'Content-Type: application/json' -d '{
  "signed_at":"2026-12-06T09:30:00","toolbox_id":"TB-02"}'
curl -s "localhost:8000/toolbox-schedule?date=2026-12-06" | python3 -m json.tool
```

排程语义要点：

- **需求展开**：一个 `toolbox_type` 时段的预约，`qty` 份权益对应 `qty` 只同类型箱，每只箱在整个 `[slot.start, slot.end]` 留在该店（同一时段的多份不能共用一只箱）。
- **链上时间**：箱的第一段要求 `最早可出发时间 + 最短路行车 ≤ 时段开始`；相邻两段要求 `上一段结束（即使用结束后最早出发）+ 最短路行车 ≤ 下一段开始`。等候不违规（按最早时刻排即可）；有向图经 Floyd-Warshall 求多跳最短路，无路即 `NO_ROUTE`。
- **固定 vs 计划**：独立借用与确认上报的箱号段是 `fixed=true`，求解时钉死；held 预约的段是 `fixed=false`，每次写操作都在 `state.lock` 内对“全部承诺”重算，必要时把未确认预约换给其他尚未固定的同类箱。
- **调查边界**：调查更正核销/账项不触发箱重排；旧确认的实际箱段永久保留为固定历史占用，调查采纳的补报合成预约带 `toolbox_exempt`，不新增箱占用。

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
  toolbox.py        工具箱纯排程内核：时间解析、有向最短路（Floyd）、MRV 回溯求解与时间线视图
  toolbox_engine.py ToolboxOps mixin：营业日盘点/行车时间/独立借用登记、整日可行性闸门、安排查询
  engine.py         VoucherService：券生命周期、付款、调查、追回与报告（预约/确认/改迁接入工具箱闸门）
  advance.py        垫款纯规则：整数分转换、垫款行未结本金、垫款方现金台账
  advance_engine.py AdvanceOps mixin：垫款方/垫款单/补贴支付回执/门店欠款与偿还
  seed.py           确定性参考数据（3 市集 / 8 门店时段 / 2 出资合同）
  server.py         stdlib HTTP 路由与服务入口（python -m voucher_service.server）
  demo_client.py    纯 HTTP 全流程剧本（含无现金互换集市与应收补贴垫款）+ 33 项断言 + 中文账项输出
  toolbox_demo_client.py 工具箱专项 HTTP 剧本（路程拒单→改路受理→借箱锁定→换未固定箱→确认固定）+ 23 项断言
tests/test_engine.py 16 个 unittest（规则、更正、挂起/追回/追加、迁移、防挤占、HTTP 冒烟）
tests/test_swap_market.py 19 个 unittest（三方循环、贪心损失、字典序、份额争用、服务优先撤销、持久化、互换后原担保结算）
tests/test_advance_lending.py 15 个 unittest（垫款方资金、分担/部分金额/上限、挂起补贴垫款、支付先还本金、
                              付款后/未付款推翻的分别追索、门店分次偿还、业务编号去重与整单原子性、旧数据兼容、HTTP）
tests/test_toolbox_scheduling.py 13 个 unittest（台位有余但路程拒单、缺路/中转/恰好到达、借箱锁定后换未固定箱并确认出账、
                              确认箱号校验与原子失败、借用不占容量、改迁整体成败原子性、取消释放、调查不挪动实际箱、
                              重启持久化、HTTP 全流程、8 并发借用仅 1 成功）
scripts/run_demo.sh          重置→起服→剧本→关停，输出 demo_output.txt
scripts/run_toolbox_demo.sh  工具箱专项：独立 data-toolbox/ 目录→起服→工具箱剧本→关停，输出 toolbox_demo_output.txt
scripts/run_tests.sh         跑全部测试（63 个）
data/                state.json / final_report.json / server.log（主剧本运行产物）
data-toolbox/        工具箱专项剧本的独立 state.json / toolbox_report.json / server.log
demo_output.txt      最近一次一键演示的完整观察记录
toolbox_demo_output.txt  工具箱专项剧本的完整中文观察记录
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
- 工具箱调度（`tests/test_toolbox_scheduling.py`，13 个）：
  - **台位有余却因路程无法接单**：capacity=8 全空，TB-1 08:00 从 ST-TA 出发、TA→TB 90 分钟（09:30 到）赶不上 09:00 时段，
    预约 422 `TOOLBOX_SCHEDULE_INFEASIBLE` 且状态快照不变；行车改 45 分钟（08:45 到）后受理；
  - 缺有向线路报 `NO_ROUTE`，经 ST-MID 两跳中转（20+20）可行；恰好 09:00 到达允许；
  - **换用尚未固定的工具箱仍能兑现**：两只同类箱 TB-A/TB-B，独立借用锁定计划箱 TB-A 后，整盘重排把 held 预约换到
    未固定的 TB-B；用 TB-A 确认被拒且无回执/核销/补贴，改用 TB-B 确认成功并生成 55 元 charge/payment，箱号时段转固定；
  - 确认缺箱号/箱未登记/类型不符分别报 `TOOLBOX_ID_REQUIRED`/`TOOLBOX_NOT_REGISTERED`/`TOOLBOX_TYPE_MISMATCH`；
  - 独立借用不占时段容量、同箱重叠借用被拒、非法时段 422、取消借用释放固定；
  - 停业改迁遇目标店路程不可行时整单失败、`state.json` 快照逐字节不变、旧预约仍 held；改路后迁移成功；
    取消前一预约释放箱链后，后一时段预约可接；
  - 重复调查采纳更早补报回执后，原确认实际使用的 TB-OLD 段仍固定在老店时段、不新增新店箱占用，重叠借用被拒，完整性校验全过；
    单纯补报回执不产生任何箱段；
  - 临时目录重启后安排与固定状态复现，重启后确认仍可固定；
  - HTTP 全流程（拒单→改路→换箱→确认→查询）+ 8 个并发同箱同时段借用仅 1 个 200、其余 422 且只落 1 行借用。
- HTTP 接口冒烟 + 状态重启加载
