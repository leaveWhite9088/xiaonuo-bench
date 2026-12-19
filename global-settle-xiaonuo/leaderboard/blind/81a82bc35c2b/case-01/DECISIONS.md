# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：全程使用 `decimal.Decimal` 与 `ROUND_HALF_UP` 定点运算，严禁二进制浮点参与金额计算。`INCLUSIVE` 含税价按品类税率 `line_gross / (1 + rate)` 剥离净额，税额由 `line_gross - line_net` 求差避免尾差；`EXCLUSIVE` 价外税在未显式传 `tax_charged` 时逐行按率计税，显式传值时按 `line_net * rate` 权重分摊并由末行闭合尾差。三方联合营销券按 `allowed_categories` 过滤正金额商品行，将商家出资折扣（`merchant_ratio` 部分）按行原价占比分摊并冲减商品税基；平台与代理出资补贴不降低默认有效不含税商品成交额（GMV）与抽成基数（除非规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"`）。
- **商业与税务理由**：平台和代理承担的补贴本质是代顾客支付货款，不应额外减少商家应确认的成交基数，但商家自担折扣直接构成商业折让并冲减税务对价。每笔完单分账后显式校验五方变动之和严格等于 `customer_paid`，任何舍入/外部传值差额由平台科目轧差吸收。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：取消按 `stage × fault_party` 矩阵裁定：`BEFORE_ACCEPT` 或 `PLATFORM` 责任全额退款（`BEFORE_ACCEPT` 同时释放单次券与退还活动预算）；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 赔付骑手 `rider_base_fee`（不含附加费与金牌激励，商家记负、骑手记正）；`CUSTOMER` 责任 `PREPARING` 留存 30% 商品额并全退配送费，`RIDER_PICKED_UP` 留存 50% 商品额且保留 100% 配送费与骑手全额收入。售后退款采用累计比例轧差（`target_cum - prev_cum`）：`GOODWILL` 全由平台承担；`FOOD_QUALITY`/`MISSING_ITEM`/`MERCHANT_DELAY` 骑手一分不扣且未追回配送费由商家承担；`ORDER_ABORTED` 累计退满 100% 时按 `ledger_entries` 历史净额精确反向回冲，使五方剩余净额严格归零（`"0.00"` 或 `"0"`）。
- **商业理由与权衡**：累计比例轧差消除了连续多次小额部分退款的舍入漂移；终局反向清零确保全额退单后账面不留 ±1 分钱死账。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：阶梯抽成优先匹配 `STORE` 专属协议，其次 `MERCHANT` 协议，兜底国家通用规则，并在区间 `[start_gmv, start_gmv + delta_gmv)` 上按各档 `[min_gmv, max_gmv)` 执行超额累进分段计费。月度清算（`periods/settle-brackets`）按全月扣除 `ORDER_ABORTED`/商家责售后退款后的真实有效净 GMV 重算应缴佣金，与已入账佣金及历史 `ADJUSTMENT` 求差并写入幂等调账分录。`debt_balance` 由已释放净结余（扣除已提现与提现中本金）小于 `0` 的缺口实时推导（此时 `available_balance = 0`）；`settlements/release` 与 `debt/clawback` 释放到期在途单后自动优先冲抵欠款。
- **商业理由与权衡**：动态推导欠款保证退款、争议罚没、增值服务扣费与退汇手续费统一遵循同一套总账守恒口径，避免账户余额表与总账双写漂移。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：门店过户（`stores/<id>/transfer`）统一在 `org_changes` 追加新归属以驱动组织树切换。`CLEAN_CUTOFF` 保持过户前历史订单归原发生时商家及代理；`ASSUME_LIABILITIES` 在保留 `orig_merchant_id`/`orig_agent_id` 的同时，将门店尚未释放（`PENDING`）的历史在途单及对应账本条目改由 `new_merchant_id` 承接，并在年度返点重算中将该门店全年订单并入新商家名下。跨境提现按 `effective_rate = rate * (1 - spread_bps / 10000)` 折算打款额；银行回单按 `paid_amount + bank_fee` 与提现 `payout_amount` 核验，未指定 `withdrawal_ids` 时执行确定性 DFS 子集凑单匹配，未命中暂存 `UNMATCHED` 并在后续提现到达时自动重配；退票将提现置为 `RETURNED` 并写入 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：保留 `orig_merchant_id` 使得 `explain_order` 在承债收购后仍可同时审计发生时归属与当前归属；子集凑单匹配在无回单引用号场景下覆盖批量合并打款对账需求。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：`schema.py` 中的 `init_schema` 全程使用 `CREATE TABLE IF NOT EXISTS` 与 `PRAGMA table_info` 检查后执行 `ALTER TABLE ... ADD COLUMN`（`ensure_columns`），绝不 `DROP TABLE`。Round 1 已落盘的订单、组织、规则与总账在 Round 2/3 启动后直接保留可读，且可通过 `aftersales.py` 的兜底列推导（如从 `delivery_pricing_json` 和 `platform_net` 还原 `orig_plat_comm`）对老订单正常发起部分退款、释放与审计。
- **动态规则与协议覆盖、双时间线 `as_of` 设计**：规则按 `(country, effective_from, effective_to, published_at)` 检索，协议按 `STORE > MERCHANT > 国家规则` 覆盖；订单、争议、提现、账本、期间状态与审计快照均记录 `occurred_at` 与 `recorded_at`，支持 `?as_of=` 回溯知晓时点状态。
- **模块拆分与刻意不做的过度抽象**：按领域拆分为 `money.py`、`schema.py`、`orgs.py`、`rules.py`、`ledger.py`、`orders.py`、`campaigns.py`、`contracts.py`、`aftersales.py`、`risk.py`、`reports.py`、`fx.py`、`periods.py`、`treasury.py`、`audit.py` 共 15 个职责单一的纯标准库模块，`app.py` 仅作轻量 HTTP 网关门面。没有引入重型 ORM 或内存状态缓存，确保多进程/重启后所有状态完全以 SQLite 为唯一事实源。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写操作统一通过 `db.transaction(immediate=True)` 开启 SQLite `BEGIN IMMEDIATE` 写锁（WAL 模式 + 30s `busy_timeout`），严格串行化营销活动预算扣减（`campaigns.reserve_order_coupons`）与提现余额校验冻结（`treasury.request_withdrawal`），并发实测中 10 线程抢 3 份预算严格 3 成 7 拒、零超支。
- **数据库索引与高频查询抑制设计**：在 `org_changes`、`store_status_events`、`rider_events`、`rules`、`orders`、`ledger_entries`、`contracts`、`disputes`、`fx_rates`、`withdrawals`、`bank_statements` 等表上建立覆盖双时间线与复合过滤的二级索引（如 `idx_orders_merchant_period`、`idx_ledger_merchant_ccy`、`idx_fx_rates_pair`）。
- **多步写链路中途故障注入与原子回滚保障**：`orders.py` 在完单更新订单状态后、写总账前调用 `check_stage_fault("FAIL_MID_SETTLEMENT")`；任意 `X-Fault-After-Writes` 或 `X-Fault-Inject` 触发的 `FaultInjectedError` 均会由 `DatabaseManager.transaction()` 完整 `ROLLBACK` 并返回 `500`。
- **已知工程边界与局限**：
  1. 银行回单自动凑单 DFS 为防止组合爆炸，在单主体同币种未核销提现单超过 25 笔时仅取最早申请的 25 笔进行子集搜索。
  2. `orders.py` 在跨币种建单时已按牌价锁定 `fx_rate_raw`，但在完单分账输出时尚未将商品行金额从 `order_currency` 按汇率乘算成另一币种再记总账（当前假设 `customer_paid` 与商品行处于同一计价口径）。
  3. 年度返点重算（`audit.py:recalculate_rebates`）目前完整覆盖了 `annual_rebate_tiers` 年度返点净差追溯与 `ASSUME_LIABILITIES` 归属汇总，但未再次逐月重跑各月超额累进佣金费率变更后的佣金差额。
  4. `get_account_balance` 中对已释放老单在 `ASSUME_LIABILITIES` 过户前的历史退款与关联争议仍按创建时或订单当前 `merchant_id` 归属，极端交叉场景可能与按发生时间切分存在边界差异。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 总账五方守恒硬校验与全额退单零尾差轧差：每次写入强制校验 `sum_5 == customer_cash_delta` 否则抛错回滚；`ORDER_ABORTED` 累计退满 100% 时按历史净额精确反向清零 | `ledger.py`: `append_ledger_entry`; `aftersales.py`: `_apply_refund_to_order` | `draft/verify_all.py` 对 `ORD_1001` 分两次部分退款至全额，断言六项净额全为 `"0.00"` |
| C2 | 三轮在线 SQLite 非破坏性表结构迁移：启动时仅执行幂等建表与 `PRAGMA table_info` 列存在性检测后的 `ALTER TABLE ADD COLUMN`，绝不 `DROP TABLE` | `schema.py`: `ensure_columns`, `init_schema` | `draft/verify_all.py` 先拉起 `snapshots/round1` 写入真实订单，再挂载同一 DB 拉起终局代码验证老单可查可退 |
| C3 | 活动预算池与账户提现高并发原子防超扣：写事务统一采用 `BEGIN IMMEDIATE`，并发抢券/提现串行校验剩余预算与 `available_balance` / `debt_balance` | `campaigns.py`: `reserve_order_coupons`; `treasury.py`: `request_withdrawal`; `app.py`: `SettlementApplication` | `draft/verify_all.py` 10 线程抢 30.00 预算（每单 10.00）严格 3 次 200 / 7 次 409，余额永不为负 |
| C4 | 超额累进阶梯分段计算、月度跌破门槛回补与已关账期间自动顺延路由：所有入账经 `resolve_open_period` 避开 `closed_periods`，年度返点自动推导 `resolved_period` | `contracts.py`: `compute_progressive_commission`; `reports.py`: `settle_brackets`; `periods.py`: `resolve_open_period`; `audit.py`: `recalculate_rebates` | `smoke_public.py`（#25/#35/#37）与 `verify_all.py` 验证关账后迟到记账成功且返点落入未关账月 |
| C5 | 乱序事件暂存汇合与中途故障注入原子回滚：先到 `complete`/`cancel`/`refund` 暂存并返回 `202`，原单到达后自动汇合；`FAIL_MID_SETTLEMENT` 触发完整事务回滚 | `orders.py`: `create_order`, `complete_order`, `cancel_order`, `_settle_completion`; `aftersales.py`: `create_refund`, `flush_pending_refunds` | `draft/verify_all.py` 验证 `ORD_OOO` 先完单后建单自动转 `COMPLETED` 及故障注入后订单保持 `CREATED`、零脏账本 |
