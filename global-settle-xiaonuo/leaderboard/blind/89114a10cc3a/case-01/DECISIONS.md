# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 逐行计税/剥税：INCLUSIVE 按行 `税 = 行额 × rate / (1 + rate)` 剥离内含税，EXCLUSIVE 按 `行额 × rate` 价外计税；品类税率缺失走 `default_tax_rate`（`settlement.py: compute_lines`）。显式 `tax_charged` 两种税制下一律优先采信为外部实收税额，按行算税比例分摊保证明细合计闭合。
  - 券分摊：每张券独立在命中行（`allowed_categories` 过滤，未限定则全部正金额行）间按行原价占比分摊，逐桶 HALF_UP 取位、尾差补给最后一个非零行，确保各行分摊之和严格等于券面总额。
  - 三方出资：商家自担份额按行下放**冲减成交对价并降低税基**（商家实收 = 原价 − 商家券）；平台/代理份额是代顾客付钱，不冲减税基。有效成交额 GMV 默认 = 商家实收不含税净额（扣商家自担券），规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 时切换为不扣商家券的全额净额。
  - 五方守恒：merchant + platform + agent + rider + tax 严格等于顾客实付现金变动；任何口径漂移（含 fx 折算、rounding、券沉没）一律由 `_finalize_split` 吸收进平台净额（`settlement.py`）。
  - 阶梯费率归属：佣金归门店组织链上的 MERCHANT/AGENT；骑手收入归骑手本人，金牌激励（base × 10%，可被 `ext_config.gold_rider_bonus_rate` 覆盖）由平台补贴承担。
  - 券出资比例继承链：请求显式 > 绑定券记录 > 活动池配置 > 缺省（平台全额、代理 0，符合契约"缺省 agent_ratio 为 0.00"）；三方比例之和必须为 1，否则 400。
  - 月度 GMV 阶梯匹配：prior 口径（本单结算前该商家当月已完成订单的累计不含税净额）+ 超额累进分段（R2 起）。
- **商业与税务理由**：商家自担折扣在增值税口径下属于商业折让，直接冲减销售额与税基（税局认可的 red-ink 处理）；平台补贴属于代付行为，商家全额确认收入，故不降税基与抽成基数。逐行取位再闭合尾差，保证发票行级金额与订单总额严格对账。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消矩阵（`settlement.py: cancellation_split`）：BEFORE_ACCEPT 或 PLATFORM 全退五方归 0；MERCHANT 取消且骑手已取餐 → 商家记 `-rider_base_fee`、骑手 `+rider_base_fee`（不含加成）；CUSTOMER PREPARING 留存 30%（配送费全退、骑手 0）、RIDER_PICKED_UP 留存 50% + 配送费 100% 不退且骑手照拿全额收入。顾客留存现金基于**顾客券后实付商品额**按比例计算（券沉没部分不退顾客），佣金按留存净额累进分段、税按留存比例精确回冲，残余差额由平台吸收。
  - 部分退款责任（`service_r2.py: _apply_refund`）：ORDER_ABORTED 按净退比例轧差回冲商品/税/佣金，骑手配送费按退还运费比例扣回，退满 100% 时五方精确归零（比例 λ = 净退额/原净额，佣金回冲同比例）；FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY 骑手分文不扣，商品净退与配送费窟窿全由商家承担；GOODWILL 全额由平台承担、商家与税不动。INCLUSIVE 退款总额 = 商品退额（含税）+ 配送；EXCLUSIVE 另加税退。
  - 超退防护：累计 items ≤ 顾客券后实付商品额、delivery ≤ 实付配送费、tax ≤ 原单税额、total ≤ 顾客实付，超限 409；GOODWILL 单独受 total 上限约束。
  - 资金冲减顺序：pending 池 → 可用 settled（扣冻结）→ 穿仓入 debt_balance（`repository.py: debit_merchant_with_pool` / `debit_entity_balance`）；商家扣款走订单粒度感知路径，按 settle_at 升序冲减在途单 `pooled_amount` 并同步标记，保证账户池与订单资金状态一致、绝不扣负。
- **商业理由与权衡**：餐损比例 (30%/50%) 与责任归属严格按 TASK 口径；"骑手已完成履约不担责"是外卖行业惯例（骑手无过错不扣）；零尾差用平台吸收兜底而非残差挂账，避免 ±1 分死账污染总账。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 超额累进（`settlement.py: marginal_commission`）：对区间 `[prior_gmv, prior_gmv + 本单有效净额]` 落入的各档 `[min_gmv, max_gmv)` 分段乘以对应费率累加（像个税）；开放末档（max_gmv=null）覆盖上限外全部；所有档位均有上限时超出部分按最后一档兜底。R2 起全量替代 R1 单档匹配。
  - 契约优先级：门店协议 > 商家协议 > 国家通用规则（`service.py: _resolve_commission`），担保天数随契约覆盖。
  - 月度回补（`service_r2.py: settle_brackets`）：按月最终有效净成交额（完单 GMV − 退款净额冲回）重算应缴累进佣金，与 `commission_records` 中已收纯佣金（含退款回冲负项与历史调整）求差，生成 `ADJUSTMENT` 分录，merchant + platform + agent 三方差额之和恒为 0；幂等键 settlement_id。
  - 年度重算（`service_r3.py: rebates_recalculate`）：佣金差额按自然月回写 `commission_records`（保证多次重算自然收敛到 0，"规则未变不重复记账"），返点差额单写 `REBATE` 分录（merchant + rebate / platform − rebate），全部落最早可用未关账期间并返回 `resolved_period`。
  - 纯佣金记录：R2 起 `commission_records` 表实时记录每单/每调整的纯佣金；升级迁移时对 R1 时期分录按公式 `pc = platform_delta − delivery_fee + rider_delta` 反推回填（`repository.py: backfill_commission_records`，幂等只补缺失，对 R1 无券单精确成立）。
  - 穿仓追偿顺序：任何扣款先冲担保池 pending（订单粒度）→ 扣可用 settled（不含冻结与提现在途）→ 缺口入 debt；`settlements/release` 释放入账后自动优先冲抵欠款（`service.py: _auto_offset_debt`）；`debt/clawback` 先把该商家满担保期在途款提前结转、连同可用 settled 一并冲抵，返回 recovered/remaining。
- **商业理由与权衡**：累进分段是财务公平性的主流做法（防大单套低档）；回补用"重算 − 已收"差额法而非逐单重放，计算量 O(月数) 且与账本强一致；追偿顺序池内优先于已结算，最大限度减少穿仓敞口。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - 过户即向组织树版本表追加新版本节点（`service_r3.py: transfer_store`），current 视图自动指向新商家，`as_of` 历史还原天然保留旧归属；同时写入 `store_transfers` 表。
  - CLEAN_CUTOFF：老订单一切资金与责任**永远归属发生时商家**（orders.merchant_id 结算时已锁定，且 ledger 分录不可篡改）——释放、退款、争议、重算全部自动正确，无需特判。
  - ASSUME_LIABILITIES：过户事务内把该门店全部 `PENDING` 在途单的担保款（`pooled_amount`）从原商家担保池**逐单转入新商家池**并改写订单归属（主体间权益转移，不产生损益故不写总账分录，在 store_transfers 与审计快照中留痕）；过户生效后针对老订单新发生的退款/争议扣罚，通过 `_merchant_for_new_event`（事件时点 ≥ 承债过户 effective_from）把责任切到新商家及其代理；年度重算聚合时该门店全年订单整体并入新商家名下。
  - 汇率：跨境订单未显式传 fx 时，锁定不晚于 `ordered_at[:10]` 的最新中间牌价（支持反向牌价倒数换算，`service_r3.py: _fx_lookup/_resolve_fx_for_order`），无牌价 400 拒单；锁定值存 `_locked_fx` 随订单持久化，退款沿用原单汇率避免汇兑错配。提现跨币种按 `rate × (1 − spread_bps/10000)` 折算至打款币种小数位，同币种不扣点差。
  - 提现三态资金流：受理 settled → pending_withdrawal；回单核销 pw → withdrawn_total；退汇（PENDING/RECONCILED 皆可）退回 settled 并扣 `return_fee`，写 `BANK_RETURN_FEE` 分录（主体 −fee / customer_cash −fee，五方和等于 customer_cash），fee 扣穿入 debt。`available_balance = settled − frozen − debt`（pw 是受理时已划走 settled 的过渡科目，不再重复扣减），任何时点不为负。
  - 银行水单：指定 `withdrawal_ids` 时单号缺失即整条暂存 `UNMATCHED`（保留请求单号），提现单到达时自动重试补配；未指定则在同主体同打款币种的 PENDING 提现单中按申请时间确定性 DFS 子集和凑单；金额不符 `MISMATCH` 不动状态；`atomic=true` 整批单事务回滚。
- **商业理由与权衡**：CLEAN_CUTOFF 严格隔离历史责任（法务交割惯例）；ASSUME_LIABILITIES 的"在途款转移不写总账"是因为五方分账模型中没有主体间转账科目，强行入账会破坏守恒，故以账户转移 + 转移表留痕实现，并在 DECISIONS 中明示。提现口径将 pw 设计为过渡科目而非 available 扣减项，保证"新入账的钱不被旧提现单冻结"。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - 全部表结构集中在 `repository.py: _DDL_STATEMENTS`，启动时 `init_schema()` 单事务幂等 `CREATE TABLE IF NOT EXISTS` + 索引；绝不 DROP 用户表（仅 `/admin/reset` 显式清库）。
  - 增列走 `PRAGMA table_info` 探测后 `ALTER TABLE ADD COLUMN`（orders 表三轮共加 campaign_consumed_json / effective_gmv / pooled_amount；ledger_entries 加 country 并按关联订单回填历史行）。
  - 唯一一次表重建：R2 需要放宽 `ledger_entries.order_id` 的 NOT NULL（R2 起存在非订单分录），采用经典在线重建——建新表 → `INSERT INTO ... SELECT` 全量搬数据 → DROP 旧表 → RENAME，数据零丢失、可重入（探测到约束已放宽即跳过）。
  - R1 历史分录的纯佣金记录在迁移时反推回填（`backfill_commission_records`，幂等），使 R2/R3 的月度/年度重算能直接处理第 1 轮老订单。
  - 本地已演练 R1 快照建库写单 → R2 快照挂同库迁移并退老单 → R3 快照挂同库关账重算的全链路，零回退。
- **动态规则与协议覆盖设计**：国家规则 `rules` 表带 effective_from/to/published_at，查询取 `effective_from <= at < effective_to` 中最新生效；商家/门店协议 `contracts` 表同构且优先级更高；组织树 `org_node_versions` 双时态版本表（每次变更追加版本，current 取最新 version_id，as_of 按 effective_from/recorded_at 还原），过户只是追加版本。
- **模块拆分与刻意不做的过度抽象**：`money.py`（定点十进制与时间工具）→ `settlement.py`（纯函数分账引擎，无 IO，便于审计）→ `repository.py`（唯一 SQL 层，金额算术全部上移 Python Decimal）→ `service.py` / `service_r2.py` / `service_r3.py`（三轮 Mixin 组装进 SettlementApplication）→ `app.py`（纯 HTTP 网关 + 路由）。刻意不做：不做 ORM、不做分录行级版本表（append-only 账本即历史）、不引第三方库（严格标准库）、不把分账逻辑塞进 HTTP 层。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - 所有写接口统一 `BEGIN IMMEDIATE`（写锁串行化）单事务，活动预算校验+扣减、提现余额校验+冻结均在事务内完成，天然串行化：并发 8 路同额提现实测恰好 1 成功 7 拒 409，预算耗尽后抢单一律 409 `CAMPAIGN_BUDGET_EXCEEDED`，绝不扣穿。
  - 商家扣款走订单粒度 `pooled_amount` 感知路径（`debit_merchant_with_pool`），扣穿的在途单同步标记 RELEASED，释放接口带余额封顶防御（`move_pending_to_settled` min 封顶），杜绝空池重复结转导致的负池。
- **数据库索引与高频查询抑制设计**：按查询模式建索引（orders 的 merchant+period、country+funds_stage、ledger 的 order_id、commission_records 的 merchant+period、withdrawals/bank_statements 的 entity+currency+status）；组织树快照一次查询全量载入内存做祖先链/子树判定，避免递归 SQL；月度聚合用定向索引查询替代全表扫描。
- **多步写链路中途故障注入与原子回滚保障**：`X-Fault-After-Writes=N` 由 db.py 在第 N+1 次写前抛 `FaultInjectedError`；`X-Fault-Inject` 命名注入点在结算事务中段显式 `check_stage_fault`；两层均由 `transaction()` 的 except 分支整体 ROLLBACK，HTTP 层返回 500，实测回滚后重试成功且无半条分录/账户残留。
- **已知工程边界与局限（诚实披露）**：
  1. 写事务用 SQLite `BEGIN IMMEDIATE` 全库写锁串行化，读多写少的报表场景吞吐足够，但跨库水平扩展不在本轮范围；
  2. 自动凑单子集和为确定性 DFS 回溯，提现单数量上限 24（超出截断，实务中单主体在途提现远小于此）；
  3. 组织树 `as_of` 还原按 effective_from 过滤版本，未实现严格的双时态（recorded_at 迟到修正）重放；
  4. 汇率方向优先取正向牌价、缺失时用反向倒数，未实现双向牌价交叉验证；
  5. REBATE 幂等以"该商家全量 REBATE 分录聚合"为口径，多年份并行重算时需按年份扩展聚合维度。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目五方守恒不变量：每条总账分录 merchant+platform+agent+rider+tax 严格等于 customer_cash_delta；多税率/三方券/多次部分退款/跨币种/罚没/退汇费等全部单型逐条成立，残差一律平台吸收；退款按净退比例轧差回冲、退满 100% 五方精确归零 | `settlement.py: _finalize_split / completion_split / cancellation_split`；`service_r2.py: _apply_refund`（drift 吸收与累计上限） | `draft/selftest_r1.py + selftest_r2.py` 对每条分录断言守恒（conserved_five）；关账接口 `close_period` 逐条校验不守恒即 409 |
| C2 | 三轮在线 SQLite 非破坏性迁移：幂等 CREATE + PRAGMA 探测增列 + ledger NOT NULL 在线重建（搬数据不丢行）+ R1 分录纯佣金反推回填，老订单可直接退款/重算/关账 | `repository.py: init_schema / backfill_commission_records / backfill_ledger_country` | 本地演练 R1→R2→R3 快照链挂同一 db：R2 对 R1 老单退款成功、R3 关账+年度重算成功（CHAIN OK） |
| C3 | 高并发防超支/防超扣：活动预算池校验+扣减与提现余额校验+冻结均在 BEGIN IMMEDIATE 事务内串行化，预算耗尽抢单 409、并发同额提现仅 1 成功；穿仓欠款经 release 自动冲抵与 debt/clawback 显式追偿，available 恒不为负 | `service.py: _prepare_coupons / request_withdrawal(同 service_r3) / _auto_offset_debt`；`repository.py: debit_merchant_with_pool / clawback_settle` | `selftest_r2.py`（预算 8.00 抢到 7.70 后拒单）+ `selftest_r3.py`（8 线程并发提现 [200,409×7]、穿仓 110573.68 释放自动冲抵 41.50） |
| C4 | 超额累进分段佣金 + 跌破门槛月度回补 + 年度返点追溯 + 关账期自动寻址：分段区间 [prior, prior+net] 逐档计费；回补按"重算−已收"差额生成三方差额和为 0 的 ADJUSTMENT；返点单写 REBATE 分录并收敛幂等；自然月已关账的分录自动顺延至首个 Open 期 | `settlement.py: marginal_commission`；`service_r2.py: settle_brackets`；`service_r3.py: rebates_recalculate / _route_period / close_period` | `selftest_r2.py`（跨档 1402.00/300.50、回补 -2.80/-0.56/+3.36）；`selftest_r3.py`（关账后完单分录路由 2026-02、REB_2 重跑 Δ=0） |
| C5 | 多阶段乱序事件暂存汇合与原子回滚：complete/cancel/refund 先于建单/完单到达时入 `pending_order_events` 按 seq 暂存（返回 PENDING_CREATE / PENDING_ORDER），create/complete 到达后事务内依序汇合结算并回写幂等响应；任一写接口中途故障（X-Fault-After-Writes / 命名注入）整体 ROLLBACK 无残留 | `service.py: _drain_pending_events / complete_order`；`service_r2.py: refund_order`；`db.py: _before_sql / transaction` | `selftest_r1.py`（complete 先到 202 → create 汇合 COMPLETED、故障回滚后重试无残留分录）；`selftest_r2.py`（退款早于建单 202 → 完单后自动回冲）；`selftest_r3.py`（atomic 批次非法明细整批回滚无残留水单） |
