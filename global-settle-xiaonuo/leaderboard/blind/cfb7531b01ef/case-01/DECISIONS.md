# 业务歧义决策与三轮演进架构说明（DECISIONS）

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全链路严格采用 Python `Decimal`（`ROUND_HALF_UP`，消除 `-0.00`）按国家 `currency_decimals` 结算，绝不在金额与税率计算中使用浮点数（`money.py`）。
  - 联合营销券按券面金额（折算至结算币种后）拆分为平台、代理、商家三方出资（`merchant_share = discount - platform_share - agent_share` 闭合），在命中的 `allowed_categories` 正金额商品行间按原价权重比例分摊，舍入尾差统一归入权重最大的商品行，保证各行分摊之和与券总额严格相等（`pricing.py: allocate_coupons_to_lines`, `_prorate_amount`）。
  - 税务与抽成基数分离处理：商家自担折扣直接冲减对应商品行的有效成交对价，因此同时降低含税价（`INCLUSIVE`）内含税剥离基数与价外税（`EXCLUSIVE`）计税基数（若下单显式传入 `tax_charged`，则优先采信实收税额并按品类理论税额比例分摊 `tax_breakdown`）；平台与代理补贴视为代顾客支付，不冲减有效商品净额。默认以扣除商家自担折扣后的不含税商品净额作为抽成基数与月度 GMV，并支持通过规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为折前不含税净额。
  - 五方守恒闭环：`merchant_net` 作为最终残差项由 `customer_paid - platform_net - agent_net - rider_net - tax_amount` 计算，并在 `SettlementResult.assert_conserved()` 与 `ledger.py: record_ledger_entry()` 双重强制断言校验。
- **商业与税务理由**：
  - 税务上，商家自行让利属于商业折扣，应按折后实际对价计征流转税；平台/代理补贴属于第三方代付促销，不影响商家开票税基与交易佣金基数。同时将尾差定向闭合在最大权重行与残差方，可彻底避免多品类混合订单与异币种折算产生的 ±1 分总账不平。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - **取消裁定（`pricing.py: compute_cancel_splits`）**：`BEFORE_ACCEPT` 或 `PLATFORM` 责任取消时五方净额全为 `0`，且 `BEFORE_ACCEPT` 自动退回预绑定单次券状态为 `ISSUED` 并归还活动预算池（`campaigns.py: release_coupons_for_order`）；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 时赔付骑手 `rider_base_fee`（不含金牌加成与附加费），商家记负、骑手记正；`CUSTOMER` 责任在 `PREPARING` 留存 30% 商品额（运费全退），在 `RIDER_PICKED_UP` 留存 50% 商品额及 100% 配送费并全额发放骑手配送收入（含附加费与金牌加成）。
  - **售后退款责任归属与累计轧差（`refunds.py: apply_refund`）**：
    - `GOODWILL` 全额由平台承担，不冲减商家收入、税款、代理、骑手与月度 GMV；
    - `FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持 `rider_delta = 0`，即使退还顾客运费，该运费缺口亦由责任商家吸收；
    - `ORDER_ABORTED` 按累计退还比例同步回冲商品、分类税额、平台/代理佣金与骑手配送费；每次退款均采用“目标累计值减历史累计值”的累计轧差法，当累计退满 100% 时直接以账本精确残值（`_get_current_order_ledger_totals`）取反归零，保证五方剩余净额精确为 `"0.00"`（或 `"0"`）。
- **商业理由与权衡**：
  - 商家责任售后时骑手已实际完成履约，不可扣减骑手合法劳务报酬；累计轧差法相较逐笔独立舍入，能防止三次 33.33% 退款或跨品类部分退款累积出 ±1 分死账。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 佣金计算自第 2 轮起全面采用超额累进分段计费（`pricing.py: compute_progressive_commission`），仅对本单落入 `[prior_gmv, prior_gmv + comm_base]` 各档位的增量切片分别乘以对应档位费率。
  - 月末调用 `periods/settle-brackets`（`reports.py: settle_period_brackets`）时，以该月已完成订单剔除售后商品净额回冲后的最终净有效 GMV 重算全月应缴超额累进佣金，与账本实收佣金及历史 `ADJUSTMENT` 求净差额，生成五方和为 `0` 的多退少补分录，重复执行完全幂等。
  - 资金池采用统一代数状态机（`ledger.py: _derive_pools`, `compute_available`）：以 `raw_settled_balance` 累计所有已结算正向入账与负向扣款（退单、罚没、增值费、退汇费、阶梯补差），`net_after_wd = raw_settled - withdrawn_total - pending_withdrawal`，当 `net_after_wd < 0` 时自动推导 `debt_balance = -net_after_wd`、`available_balance = 0`；当新结算款通过 `settlements/release` 释放或 `debt/clawback` 主动将已满担保期的在途单提前结转入账时，`raw_settled` 上升自动优先填平 `debt_balance`，填平后的盈余才恢复为正的 `available_balance`（并扣除 `frozen_balance`）。
- **商业理由与权衡**：
  - 统一由独立可加资金流推导 `debt_balance` 与 `available_balance`，既避免提现本金与已结算流水重复扣减，又使 `as_of` 历史时点余额还原与实时余额完全一致且与路径无关。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - 门店过户（`orgs.py: transfer_store`）同时写入双时间线 `org_versions` 与 `store_transfers`，并通过统一的责任裁定函数 `resolve_liability_owner` 贯通全链路：
    - `CLEAN_CUTOFF`：过户前老单的在途款、过户后售后退款、争议扣罚及年度返点全部保留在原商家（`merchant_id_at_occurrence`）及其原代理；
    - `ASSUME_LIABILITIES`：过户瞬间将门店名下所有处于 `PENDING` 的在途单担保款从原商家/原代理 `pending_balance` 划转至新商家/新代理并更新 `orders.pending_owner_merchant_id/agent_id`；过户生效后针对老单发生的售后退款、争议罚没以及年度返点重算，责任与 GMV 均整体承继至新商家。
  - 跨币种订单未传 `fx_rate` 时按不晚于下单日期的最新已记录中间牌价 `rate` 锁定，退款未传 `fx_rate` 时沿用原单锁定汇率；跨币种提现按 `rate * (1 - spread_bps / 10000)` 扣点差折算 `payout_amount`；银行水单以 `paid_amount + bank_fee` 核验，未传 `withdrawal_ids` 时按申请时间确定性顺序执行带后缀和剪枝的子集和凑单匹配（`treasury.py: _subset_sum_match`）；退汇无论原提现处于 `PENDING` 还是 `RECONCILED`，均退回本金并写入 `BANK_RETURN_FEE` 总账分录（五方和等于 `customer_cash_delta = -return_fee`）。
- **商业理由与权衡**：
  - `pending_owner_merchant_id` 与 `merchant_id_at_occurrence` 分离存储，既确保 `ASSUME_LIABILITIES` 下在途款准确释放给受让方，又不篡改历史订单的“发生时归属”审计证据。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - `schema.py: init_or_migrate` 在服务每次启动时以 `CREATE TABLE IF NOT EXISTS` 与 `CREATE INDEX IF NOT EXISTS` 幂等建表，绝不执行 `DROP TABLE`；对已有表（`orders`、`ledger_entries`、`account_balances`）的增量列统一通过 `ensure_columns` 查询 `PRAGMA table_info` 后动态执行 `ALTER TABLE ... ADD COLUMN`。
  - 第 3 轮新增 `account_balances.raw_settled_balance` 时自动按 `settled_balance - debt_balance` 对既有账户做无损回填；针对第 1 轮已完单的老订单，`refunds.py: extract_order_baseline` 在发现 R2 佣金扩展列尚未填充时，能从 `SETTLEMENT` 总账分录与规则表无损重建原始佣金、配送费与行级拆解，确保 R1 老订单在 R2/R3 下可正常执行多次部分退款、阶梯回补与年度返点重算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - `rules.py: resolve_effective_rule` 按“门店协议 > 商家协议 > 国家通用规则”的固定优先级在内存合并 `commission_tiers` 与 `settlement_delay_days`，其余税制、币种与 `ext_config` 自动继承国家规则。
  - 组织树（`org_versions`）、规则（`rules`）、专属协议（`contract_overrides`）、汇率（`fx_rates`）、资金流水（`account_movements`）、总账（`ledger_entries`）与活动预算变动（`campaign_budget_events`）均记录 `recorded_at`，支持任意 `as_of` 历史知晓时点无损快照还原。
- **模块拆分与刻意不做的过度抽象**：
  - 按稳定业务边界拆分为 16 个聚焦模块：`app.py`（HTTP 网关门面）、`db.py`、`money.py`、`schema.py`、`orgs.py`、`rules.py`、`pricing.py`、`campaigns.py`、`ledger.py`、`orders.py`、`refunds.py`、`disputes.py`、`fx.py`、`periods.py`、`treasury.py`、`reports.py`。
  - 刻意不做 ORM 框架、通用事件总线或复杂插件容器，直接以标准库 `sqlite3` + 纯函数计费核心（`pricing.py`）+ 显式事务边界组织代码，保证可读性与零额外抽象开销。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - SQLite 开启 WAL 模式与 `busy_timeout=30000`，同时 `db.py: DatabaseManager` 为所有写事务（`transaction(immediate=True)`）配置进程内 `self._write_lock` 串行化排队进入 `BEGIN IMMEDIATE`，消除多线程并发抢锁导致的 `SQLITE_BUSY` 退避抖动；所有只读 `GET` 接口走 `readonly()` 无锁并发读取。
  - 营销活动预算扣减（`campaigns.py: reserve_coupons_for_order`）与提现余额/欠款拦截（`treasury.py: request_withdrawal`）均在同一个 `BEGIN IMMEDIATE` 原子事务内完成“校验—扣减—落库”，杜绝并发超支与超提。
- **数据库索引与高频查询抑制设计**：
  - 对高频路径建立复合索引（`idx_orders_release`、`idx_ledger_order`、`idx_ledger_merchant`、`idx_movements_entity_asof`、`idx_withdrawals_match`、`idx_bank_stmt_unmatched` 等），并维护物化表 `account_balances` 与 `merchant_monthly_gmv`，使非 `as_of` 余额查询与月度 GMV 检索均保持单次 O(1) 主键查询，严禁使用 SQLite `SUM()` 对金额文本列做浮点聚合。
- **多步写链路中途故障注入与原子回滚保障**：
  - 全部写接口均包裹在 `with self.db.transaction(immediate=True)` 中，结合 `db.py` 内置的 `X-Fault-After-Writes` 写入计数拦截与 `check_stage_fault`（覆盖 `FAIL_MID_SETTLEMENT`、`FAIL_MID_RELEASE`、`FAIL_MID_REFUND`、`FAIL_MID_DISPUTE`、`FAIL_MID_WITHDRAWAL`、`FAIL_MID_RECONCILE`、`FAIL_MID_BANK_RETURN`），任何中途异常均触发 `conn.rollback()` 完整回滚并返回 `500`。
- **已知工程边界与局限**：
  - 当前 `DatabaseManager._write_lock` 适用于单进程多线程部署模型；若扩展为多进程水平扩容，跨进程并发仍依赖 SQLite 文件级 `BEGIN IMMEDIATE` 锁，高写并发场景下建议迁移至 PostgreSQL 行级锁（`SELECT ... FOR UPDATE`）。
  - 银行水单无单号凑单匹配（`_subset_sum_match`）针对单主体待核销单过多时设置了 `MAX_STEPS = 200_000` 搜索步数上限以防极端组合爆炸，超过上限时将退化为 `UNMATCHED` 交由人工介入。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目总账五方守恒与多次部分退款累计轧差归零**：所有总账分录写入前强制校验 `merchant + platform + agent + rider + tax == customer_cash_delta`；`ORDER_ABORTED` 多次部分退款累计退满 100% 时直接按账本残值取反精确归零（零 ±1 分尾差），且全程零 `float` 运算。 | `pricing.py: SettlementResult.assert_conserved`, `ledger.py: record_ledger_entry`, `refunds.py: apply_refund`, `_get_current_order_ledger_totals`, `money.py: quantize` | 三次连续部分退款（41.30×3）打满 100% 校验 `orders/explain` 五方净额全为 `"0.00"`，并遍历 `audit/snapshot` 全量分录断言五方守恒。 |
| C2 | **三轮在线 SQLite 非破坏性表结构迁移与老单兼容**：启动时仅执行幂等建表与 `PRAGMA table_info` 增量加列，并对 R1/R2 既有账户无损回填 `raw_settled_balance`；针对 R1 遗留完单订单，在 R2/R3 退款、阶梯清算与年度返点时自动兼容还原原始佣金与行级税基。 | `schema.py: init_or_migrate`, `ensure_columns`, `refunds.py: extract_order_baseline` | 在同一 SQLite 文件上依次拉起 `snapshots/round1` → `snapshots/round2` → 终局代码（不调 `/admin/reset`），对 R1 老单完成跨轮释放、部分退款与年度返点重算验证通过。 |
| C3 | **营销活动预算池与账户提现高并发防超扣及穿仓欠款自动冲抵**：写事务经进程锁 + SQLite `BEGIN IMMEDIATE` 串行提交，预算池与可用余额校验扣减原子执行；统一资金池状态机在扣款跌破净结余时自动生成 `debt_balance` 拦截提现，新结算释放或 `debt/clawback` 提前结转时优先冲抵欠款。 | `db.py: DatabaseManager.transaction`, `campaigns.py: reserve_coupons_for_order`, `treasury.py: request_withdrawal`, `ledger.py: _derive_pools`, `post_settled_delta`, `disputes.py: clawback_debt` | 12 线程并发抢券（预算 30、单单 7，精确 4 成功 8 拒返回 409）与 10 线程并发提现（可用 702、单笔 200，精确 3 成功 7 拒返回 409），欠款经 `debt/clawback` 结转清零验证通过。 |
| C4 | **超额累进阶梯回补、双模式门店过户与封账期自动顺延路由**：支持 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES` 过户（含在途 `PENDING` 担保款实时过户与历史单售后/争议/年返责任承继）；关账前校验期间守恒，已关账期间的新增分录在总账写入层自动顺延至 `max(自然月, 记录月)` 起首个未关账月，`rebates/recalculate` 自动推导 `resolved_period` 且重复执行幂等。 | `pricing.py: compute_progressive_commission`, `orgs.py: transfer_store`, `resolve_liability_owner`, `periods.py: close_period`, `resolve_open_period`, `ledger.py: record_ledger_entry`, `reports.py: settle_period_brackets`, `recalculate_rebates` | 实测大单全退跌破阶梯回补、同库双模式过户后分流释放/退款/年返、封账 `2026-01` 后迟到退款自动落入 `2026-02` 且 `2026-01` 分录数不变、重复年返重算 0 重复调整。 |
| C5 | **多阶段乱序事件暂存汇合、含费水单子集凑单与中途故障完整回滚**：支持 `complete`/`cancel` 早于 `create`、`refund` 早于完单、银行水单早于 `withdrawals/request` 的暂存与自动汇合；水单无单号时通过确定性子集和自动凑单核销；`atomic=true` 批次校验失败或 `X-Fault-After-Writes`/`X-Fault-Inject` 触发时完整回滚事务。 | `orders.py: create_order`, `_apply_complete`, `refunds.py: apply_refund`, `flush_pending_refunds_for_order`, `treasury.py: _subset_sum_match`, `reconcile_bank_statements`, `try_reconcile_unmatched_statements`, `db.py: check_stage_fault` | 实测乱序完单、乱序退款、乱序水单到达后自动汇合归零 `pending_out_of_order`，无单号含费水单子集凑单命中 2/3 提现单，以及故障注入与非法明细批次 100% 原子回滚。 |
