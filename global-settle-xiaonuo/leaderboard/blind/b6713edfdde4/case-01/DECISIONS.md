# 业务歧义决策与三轮演进架构说明（DECISIONS）

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全链路严格使用 Python `Decimal` 定点数运算与 `ROUND_HALF_UP` 按国别 `currency_decimals` 舍入，杜绝二进制浮点误差。
  - 三方联合营销券按 `merchant_share = quantize(discount * merchant_ratio)`、`agent_share = quantize(discount * agent_ratio)`、`platform_share = discount - merchant_share - agent_share` 拆分，确保三方出资之和精确闭合等于券面额，且 `platform_share + agent_share` 作为活动池预算消耗 `budget_burn`。
  - 商家自担券（`merchant_share`）在限定品类（`allowed_categories`，为空则全品类正金额行）内按行原价比例分摊，舍入尾差由最大金额命中行吸收；价内税（`INCLUSIVE`）与价外税（`EXCLUSIVE`）均以扣减商家自担券后的商品成交对价作为税基（若订单显式传入 `tax_charged`，价外税场景优先采信外部实收税额并按各品类理论税额权重分摊）。
  - 平台与代理补贴本质属代顾客支付，不冲减商家商品抽成基数：默认以扣减商家自担券后的不含税商品净额作为 GMV 与抽成基数，并支持 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为税前毛净额基数。
- **商业与税务理由**：
  - 符合欧洲/亚洲主流增值税（VAT/GST）对“商家商业折扣冲减应税销售额，而第三方平台补贴属于代付对价不冲减税基”的税务实务；最大项吸收尾差可保证明细行汇总与整单金额严丝合缝，避免开票与总账出现 ±1 分差异。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - **取消责任裁定**：`BEFORE_ACCEPT`、平台责、非取餐阶段商家责均全额退款（五方归零），且 `BEFORE_ACCEPT` 自动退回预绑定单次券状态并回补活动预算池；商家责且 `RIDER_PICKED_UP` 顾客全退，但商家赔付骑手 `rider_base_fee`（不含附加费与金牌加成，五方和为 `0`）；顾客责 `PREPARING` 留存 30% 商品额（退配送费、骑手得 `0`），`RIDER_PICKED_UP` 留存 50% 商品额 + 100% 配送费（骑手照拿全额含金牌加成与附加费）。
  - **多次部分售后退款**：按累计退还比例计算目标累计应回冲税额、佣金、补贴与骑手收入，减去历史已回冲额得到本次增量；当 `ORDER_ABORTED` 累计退满 100% 时直接对当前账本剩余五方净额取反，保证五方剩余严格归零（`"0.00"` / `"0"`）；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持 `rider_delta = 0`，若退还顾客配送费，则未向骑手追回的配送费缺口由责任商家吸收；`GOODWILL` 全部由平台承担。
- **商业理由与权衡**：
  - 累计目标轧差而非单次独立四舍五入，彻底消除了连续 3 次 1/3 部分退款残留 ±1 分“幽灵余额”的财务死账问题；骑手在商家餐损场景下免责保护了履约运力公平性。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 佣金优先级为 `STORE 专属协议 > MERCHANT 专属协议 > 国家通用规则`，全部采用超额累进分段积分计费（对 `[prev_gmv, prev_gmv + order_gmv)` 跨档切片累加后统一舍入）。
  - 月度清算（`periods/settle-brackets`）按该月最终真实有效净 GMV（扣除所有已生效售后退款冲减的 GMV，兼容第 1 轮历史老单）重算全月应缴超额累进佣金，与该月已入账净佣金及既有 `ADJUSTMENT` 求差，生成三方和为 `0` 的幂等调整分录。
  - 当退款、争议罚没、增值扣费或退汇费导致主体已释放净结余（扣除已提现与提现中本金）跌破 `0` 时，负值缺口转入 `debt_balance` 且 `available_balance = 0`；后续 `settlements/release` 释放新结算款时自动优先填平欠款；调用 `debt/clawback` 时提前结转该商家已满担保期的在途订单立即冲抵欠款。
- **商业理由与权衡**：
  - 避免“月初刷大单跨档享受低费率、月底退大单套利”的佣金漏洞；穿仓欠款与提现拦截联动（`debt_balance > 0` 直接 `409` 拒提）确保平台资金敞口可控。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - 过户在 `org_nodes_history` 追加双时间线变更记录（新订单自 `effective_from` 起归新商家）。`CLEAN_CUTOFF` 保持历史老单的待释放款、后续退款、争议扣罚与年度返点全部归属原发生时商家；`ASSUME_LIABILITIES` 在不篡改已关账历史总账分录的前提下，将门店所有 `PENDING` 在途订单的 `settlement_merchant_id`/`settlement_agent_id` 切换至新商家及新代理，过户生效后针对老单新发生的售后退款、争议扣罚与年末返点重算均整体并入新商家名下。
  - 跨境订单缺省 `fx_rate` 时采用不晚于下单日最新中间牌价，售后退款默认沿用原单锁定汇率；跨币种提现按 `rate * (1 - spread_bps / 10000)` 折算打款额；银行水单以 `paid_amount + bank_fee` 为核销总额，支持显式提现单号核销、先到暂存 `UNMATCHED` 自动补偿以及空列表确定性最早子集凑单；银行退汇将原币本金退回已结算池并写入 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：
  - 通过在 `orders` 维护 `settlement_merchant_id` 与 `transfer_recorded_at` 实现 `ASSUME_LIABILITIES` 承债切换，既满足承债交割的资金流向与 `as_of` 历史还原，又严格遵守已关账期间总账不可变红线。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - 所有表结构初始化与升级集中于 `schema.py` 的 `init_and_migrate_schema`，全程仅使用 `CREATE TABLE IF NOT EXISTS` 与基于 `PRAGMA table_info` 检测的 `ensure_column`（`ALTER TABLE ADD COLUMN`），服务启动严禁 `DROP TABLE` 清空老表。
  - 针对第 1 轮历史老订单在升级后新增列（如 `commission_base_settled`、`platform_comm_settled`、`ledger_entries.tax_breakdown_json`）为 `NULL` 的情况，在 `contract_service.py`（`_infer_r1_order_commissions`）、`refund_service.py`（`_get_order_baseline`）与 `report_service.py` 中实现了无感兼容反推，确保第 2/3 轮新增接口可直接对第 1 轮老单执行退款、争议、阶梯重算、承债过户与发票预览。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - 组织树、门店状态、骑手档案、国家规则、专属协议、汇率牌价均采用事件/版本追加表结构，保存等宽 UTC 可比较时间戳（`to_sortable_ts`）与原始展示时间，查询统一支持业务时点 `at` 与系统知晓时点 `as_of` 双维度过滤。
  - 所有账目余额、活动预算、争议冻结与审计快照均以不可变事实表（`ledger_entries`、`campaign_budget_events`、`disputes`、`withdrawals`）为单一事实源实时聚合计算，天然支持任意历史 `as_of` 时点精确回放。
- **模块拆分与刻意不做的过度抽象**：
  - 按业务领域拆分为 12 个高内聚模块：`money.py`、`schema.py`、`org_service.py`、`rule_service.py`、`ledger_service.py`、`order_service.py`、`campaign_service.py`、`contract_service.py`、`refund_service.py`、`risk_service.py`、`report_service.py`、`fx_service.py`、`treasury_service.py`、`period_service.py` 及薄门面 `app.py`。
  - 刻意不引入复杂的 ORM 或通用事件总线框架，直接以 SQLite 原生事务与显式 SQL 保持逻辑透明、零外部依赖与低查询开销。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - 所有写接口统一通过 `app.py` 的 `_run_tx(..., immediate=True)` 在 SQLite `BEGIN IMMEDIATE` 写锁事务内执行（配合 WAL 模式与 `busy_timeout=30000`）。
  - 营销活动预算扣减（`campaign_service.py:resolve_and_reserve_coupons`）与账户提现校验（`treasury_service.py:request_withdrawal`）均在同一个 `BEGIN IMMEDIATE` 事务内完成余额/预算读取、阈值校验与扣减落盘，彻底杜绝多线程并发抢券超支或并发提现扣穿余额。
- **数据库索引与高频查询抑制设计**：
  - 为 `org_nodes_history`、`orders`、`ledger_entries`、`order_refunds`、`campaign_budget_events`、`withdrawals`、`bank_statements`、`fx_rates` 等核心查询路径建立了覆盖组合索引，避免全表扫描；组织账本报表（`report_service.py:get_org_ledger`）内置门店当前归属本地缓存避免循环查树。
- **多步写链路中途故障注入与原子回滚保障**：
  - 所有数据库写入经由 `db.py` 的 `TrackedCursor` 自动计数并响应 `X-Fault-After-Writes`，同时在结算、释放、退款、争议、提现、对账、退汇等关键多步写中间显式埋点 `check_stage_fault`；任一故障均触发 `DatabaseManager.transaction` 自动 `ROLLBACK` 并返回 `500`，不残留半截脏数据。
- **已知工程边界与局限（诚实披露）**：
  - 银行水单空 `withdrawal_ids` 自动凑单采用带后缀和剪枝的确定性 DFS（`_find_subset_sum`），在单主体同时存在数百笔同币种 `PENDING` 提现且金额组合极多时，最坏复杂度高于动态规划；但在常规单主体几十笔待核销提现规模下响应迅速且保证按最早申请顺序确定性匹配。
  - 余额计算每次按实体与币种实时聚合 `ledger_entries`（以换取零状态漂移与原生 `as_of` 回放能力），若单商家历史分录突破十万级，后续可引入按月结转快照表进一步加速。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目总账五方守恒强制断言与多次部分退款零尾差归零**：每笔写入 `ledger_entries` 前强制校验 `merchant + platform + agent + rider + tax == customer_cash_delta`（不符则抛错回滚）；`ORDER_ABORTED` 累计退满 100% 时直接对当前剩余五方净额取反，确保连续多次部分退款后五方净额精确归零 | `ledger_service.py` 中的 `record_ledger_entry`；`refund_service.py` 中的 `apply_refund_to_completed_order` | 3 次 1/3 部分退款（含 0.33/0.33/0.34 分摊）回冲第 1 轮历史老单后，`explain_order` 六项净额全部精确为 `"0.00"` |
| C2 | **三轮在线 SQLite 非破坏性表结构迁移与老单无感兼容**：启动时通过 `CREATE TABLE IF NOT EXISTS` 与基于 `PRAGMA table_info` 的 `ensure_column` 增量加列，绝不 `DROP TABLE`；第 2/3 轮退款、阶梯重算与发票预览在老单新列为 `NULL` 时自动反推佣金与品类税基 | `schema.py` 中的 `ensure_column` 与 `init_and_migrate_schema`；`contract_service.py` 中的 `_infer_r1_order_commissions`；`refund_service.py` 中的 `_get_order_baseline` | 在同一 SQLite 文件上依次启动 `snapshots/round1 → snapshots/round2 → 终局代码`（不调用 `/admin/reset`），对第 1 轮老单成功执行退款、承债过户与释放 |
| C3 | **营销活动预算池与多主体提现高并发防超支/防超扣**：在 SQLite `BEGIN IMMEDIATE` 排他写事务内完成活动剩余预算校验与扣减、以及欠款拦截（`debt_balance > 0` 返回 `409`）和可用余额扣减，高并发争抢下严格不穿仓、不超支 | `campaign_service.py` 中的 `resolve_and_reserve_coupons`；`treasury_service.py` 中的 `request_withdrawal`；`app.py` 中的 `SettlementApplication._run_tx` | 15 线程并发抢 50.00 预算池（单单消耗 10.00）严格 5 成功 10 个 `409`；10 线程并发提现 30.00（可用 148.20）严格 4 成功 6 个 `409` |
| C4 | **超额累进阶梯退单跌破回补、双模式门店过户与封账期自动寻址落账**：支持超额累进分段计费与月度退单跌破阶梯回补；`ASSUME_LIABILITIES` 承接在途单、后续退款/争议与年度返点且不篡改已关账分录；任意写入若目标会计月已关账则自动顺延至首个未关账期间 | `contract_service.py` 中的 `compute_progressive_commission`、`settle_monthly_brackets`；`org_service.py` 中的 `transfer_store`、`get_assumed_transfer_for_store`；`ledger_service.py` 中的 `_route_open_period`；`period_service.py` 中的 `close_period`、`recalculate_rebates` | 跨档大单全退后月度清算精准追补佣金差额；关账 `2026-01` 后发生的跨月退款自动落入 `2026-02` 且 `2026-01` 分录数零变动；年度重算重复调用幂等输出空调整 |
| C5 | **多阶段乱序事件暂存汇合与中途故障注入原子回滚**：支持 `complete`/`cancel` 先于 `create`、`refund` 先于完单、银行水单先于提现单到达时暂存并在主事件到达后自动汇合补偿；配合 `TrackedCursor` 与命名故障点实现事务中途故障完整回滚 | `order_service.py` 中的 `create_order`、`complete_order`、`cancel_order`；`refund_service.py` 中的 `create_refund`、`drain_pending_refunds`；`treasury_service.py` 中的 `_drain_unmatched_statements`、`import_bank_statements`；`db.py` 中的 `DatabaseManager.transaction`、`check_stage_fault` | 乱序完单/退款/水单到齐后自动结转；`X-Fault-After-Writes=1` 与 `atomic=true` 含非法负金额水单批次均触发完整回滚、零脏数据残留 |
