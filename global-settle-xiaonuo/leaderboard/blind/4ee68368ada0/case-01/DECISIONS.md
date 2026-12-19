# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文档如实记录 `global-settle-xiaonuo` 三轮增量演进（#01–#38 共 38 个业务接口）中的商业边界裁量、在线数据库平滑升级设计、并发与一致性机制，以及 5 条可在源码中直接核验的核心声明。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全链路金额统一使用 Python `decimal.Decimal` 与 `ROUND_HALF_UP` 定点舍入（`money.py`），严格对齐国家规则 `currency_decimals`（如 `EUR`/`SGD` 两位，`JPY` 零位），杜绝科学计数法与 `-0.00`。
  - 含税价（`INCLUSIVE`）按品类税率逐行反算 `line_net = quantize(line_gross / (1 + rate))`，`line_tax = line_gross - line_net`；价外税（`EXCLUSIVE`）按 `line_tax = quantize(line_net * rate)` 计征，若订单显式传入 `tax_charged`，则以显式税额为准并将差额轧入金额最大商品行。
  - 三方联合优惠券（`platform_ratio + agent_ratio + merchant_ratio == 1`）按 `allowed_categories`（缺省全部正金额行）及各行原价权重调用 `allocate_proportional` 分摊，尾差轧入权重最大行；平台与代理出资部分计入营销活动 `budget_used`。
  - 商家自担折扣直接冲减商品税基与成交净额；默认以扣除商家自担券后的不含税商品净额作为有效 GMV 与抽成基数，规则 `ext_config.commission_base_mode == "GROSS_EX_TAX"` 时切换为券前不含税商品原净额。
- **商业与税务理由**：平台和代理补贴在会计实质上属于第三方代付销售对价，不构成商家自身的价格折让，因此仅商家自担折扣应降低税务开票基数；而所有正/负行分摊与五方分账均以商家净额作为唯一尾差吸收点，确保 `merchant + platform + agent + rider + tax == customer_paid` 严格守恒。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消结算：`BEFORE_ACCEPT` 或 `fault_party == "PLATFORM"` 五方全归零，且 `BEFORE_ACCEPT` 取消会恢复关联单次优惠券状态为 `ISSUED` 并在 `campaign_usages` 追加负向冲销释放活动预算；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 时按 `rider_base_fee`（不含金牌加成与附加费）赔付骑手空跑费，由商家全额承担；`CUSTOMER` 违约在 `PREPARING` 留存 30% 商品额（退配送费、骑手得 0），在 `RIDER_PICKED_UP` 留存 50% 商品额及 100% 顾客实付配送费（骑手全额拿单含附加费与金牌激励，补贴差额由平台吸收）。
  - 售后退款：`ORDER_ABORTED` 同步按累计比例回冲商品、税、佣金、券补贴与骑手配送费，且累计退满 100%（无外部汇率覆写时）直接对本单已有 `SETTLEMENT + REFUND` 账本求和取反，确保五方净额精确归零；`FOOD_QUALITY`/`MISSING_ITEM`/`MERCHANT_DELAY` 严禁扣回骑手收入，未追回的配送费缺口通过五方守恒轧差公式由责任商家承担；`GOODWILL` 全额由平台承担，不动税与商家收入。
- **商业理由与权衡**：采用「累计目标减去已退金额」而不是逐次独立四舍五入，既避免多次小额部分退款产生累计漂移，也能在全额中止退款时彻底消除 ±1 分钱死账；同时明确区分「履约中止」与「商家售后责任」，保护已完成配送的骑手权益。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 第 1 轮快照（`snapshots/round1`）按 `[min_gmv, max_gmv)` 平档匹配；第 2 轮起升级为超额累进分段计费（`domain.compute_progressive_commission` 与 `progressive_fee_cumulative`），协议优先级为 `STORE > MERCHANT > 国家通用规则`（`resolve_contract_override`）。
  - 月度阶梯清算（`periods/settle-brackets`）按 `(merchant_id, country, period)` 统计所有 `SETTLEMENT + REFUND + ADJUSTMENT` 的 `commission_base_delta` 得出最终有效净 GMV，重算应缴超额累进佣金并与已记 `platform_comm_delta`/`agent_comm_delta` 求差，幂等写入 `ADJUSTMENT` 分录。
  - 多资金池不单独维护易漂移的冗余余额列，而是在 `get_merchant_debt_and_equity` / `get_entity_pool_state` 中从 `ledger_entries`、`disputes`、`withdrawals` 实时聚合：`raw_equity = settled_raw - withdrawn_total - pending_withdrawal`；一旦 `raw_equity < 0`，欠款池 `debt_balance = -raw_equity`，`settled_balance` 与 `available_balance` 归零。后续 `settlements/release` 释放的新款项天然优先填平 `debt_balance`；主动追偿 `debt/clawback` 会将商家名下 `release_eligible_at <= recorded_at` 的已满担保期待结算订单立即结转并冲抵欠款。
- **商业理由与权衡**：从单一事实源（不可变账本 + 争议/提现状态表）推导多资金池状态，可以从根本上消除并发退款、罚没、扣费与历史时点查询（`as_of`）之间的状态不一致风险。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - `stores/<store_id>/transfer` 统一写入 `store_transfers` 并追加 `org_events`，使组织树、`explain` 与 `orgs/ledger?attribution_mode=CURRENT` 自动感知新归属。
  - `CLEAN_CUTOFF` 下过户前历史订单的在途释放、售后退款、订单关联争议及年度返点重算继续归属原发生商家及代理；`ASSUME_LIABILITIES` 下不仅将未释放 `PENDING` 在途订单的 `beneficiary_merchant_id/agent_id` 切换至新商家（原期间未关账则同步更新 `PENDING` 账本归属；若原期间已关账，则在 `settlements/release` 时于未关账期间写入以 `platform_delta` 对冲中转的零和 `TRANSFER_OUT`/`TRANSFER_IN` 分录 pair，兼顾封账不可变性与每行五方严格守恒），而且过户生效后针对历史老单新发生的退款/关联争议通过 `resolve_liability_owner` 改由新商家及新代理承担，年末 `rebates/recalculate` 亦将该门店全年订单并入新商家核算。
  - 跨币种订单在下单未传 `fx_rate` 时自动取 `ordered_at[:10]` 最新牌价并锁定 `fx_rate_used`，后续未指定汇率的退款默认沿用锁定汇率；跨币种提现按 `rate * (1 - spread_bps / 10000)` 扣点差并四舍五入至打款币种小数位。银行回单核销按 `paid_amount + bank_fee == sum(payout_amount)` 校验，指定提现单未齐或无指定子集未命中时暂存 `UNMATCHED` 并在新提现到达后自动重试匹配；退汇冲正将原提现单置为 `RETURNED`（本金自动回流可用/已结算池）并将退汇手续费记为 `BANK_RETURN_FEE` 落入未关账期间。
- **商业理由与权衡**：用 `TRANSFER_OUT`/`TRANSFER_IN` 的内部中转科目解决「已封账期间不允许原地修改」与「在途款承债交割」之间的冲突，使单行五方守恒校验和跨双期平台零净额同时成立。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：`schema.py` 中维护 `SCHEMA_VERSION`（1 → 2 → 3），所有建表均使用 `CREATE TABLE IF NOT EXISTS`，绝不在 `init_schema` 中执行 `DROP TABLE` 或清空数据；对既有 `orders`、`order_lines`、`ledger_entries` 表的字段扩展统一走幂等 `ensure_column`（检查 `PRAGMA table_info` 后 `ALTER TABLE ... ADD COLUMN`）。针对第 1 轮历史老单，`_backfill_r1_columns` 在启动时幂等回填 `commission_base_net`、`platform_commission_raw`、`agent_commission_raw` 及 `order_lines.effective_*`，保障第 2/3 轮上线后可直接对第 1 轮老单发起部分退款、阶梯重算、过户与返点追溯。
- **动态规则与协议覆盖、双时间线 `as_of` 设计**：所有时间字段均通过 `money.norm_iso` 归一化为固定宽度 UTC ISO-8601 字符串存储（同时保留原始 `*_raw` 用于响应输出），确保 SQLite 字典序比较与时间序严格等价。组织树、门店状态、骑手档案、规则、协议覆盖、汇率牌价及封账期间均按 `(effective_from / effective_date, recorded_at / published_at)` 双维度检索；查询端点支持 `?as_of=` 过滤知晓时点。
- **模块拆分与刻意不做的过度抽象**：拆分为 7 个职责清晰的纯标准库模块：`money.py`（定点数与时间戳）、`schema.py`（在线迁移与建表索引）、`domain.py`（组织/权限/税费/累进佣金/汇率/多资金池核心算法）、`service.py`（R1 主流程及跨轮集成）、`service_ext.py`（R2 扩展能力 Mixin）、`service_r3.py`（R3 全球清结算与封账 Mixin）、`app.py`（HTTP 网关薄门面）。保留 starter `db.py` 不做侵入修改，确保故障注入钩子与查询计数口径完全一致；没有引入 ORM、事件总线或复杂插件框架。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写事务统一通过 `db.transaction(immediate=True)` 开启 SQLite `BEGIN IMMEDIATE` 排他写事务。高并发抢券下单（`create_order`）在事务内串行校验单次券状态、过期时间与活动 `budget_used + budget_need <= budget_cap`；高并发提现（`request_withdrawal`）在事务内串行校验 `debt_balance == 0` 与 `amount <= available_balance`，实测 10 线程并发竞争下零超支、零超提。
- **数据库索引与高频查询抑制设计**：在 `org_events(node_id, effective_from, recorded_at)`、`store_status_events`、`rider_events`、`rules(country, effective_from, published_at)`、`orders(merchant_id_at_occurrence, country, status, period)`、`orders(country, funds_stage, release_eligible_at)`、`ledger_entries(order_id)`、`ledger_entries(merchant_id, currency, recorded_at)`、`ledger_entries(agent_id, currency, recorded_at)`、`ledger_entries(rider_id, currency, recorded_at)`、`ledger_entries(merchant_id, country, period)`、`campaign_usages(campaign_id, recorded_at)`、`withdrawals(entity_id, currency, status)`、`bank_statements(entity_id, currency, status)`、`fx_rates(base_currency, quote_currency, effective_date, recorded_at)` 等高频路径建立了复合索引；`get_org_ledger` 对门店当前归属解析使用请求内 dict 缓存避免重复向上回溯。
- **多步写链路中途故障注入与原子回滚保障**：`create_order`（含乱序事件 drain）、`_apply_complete_in_tx`（含乱序退款 drain）、`_apply_cancel_in_tx`、`_apply_refund_in_tx`、`resolve_dispute`、`request_withdrawal`、`import_bank_statements(atomic=True)` 均在单事务内执行，并在核心写入步骤间调用 `check_stage_fault("FAIL_MID_SETTLEMENT")`，同时全程经由 `TrackedConnection` 自动支持 `X-Fault-After-Writes`。任一故障抛出异常时由 `db.transaction` 自动 `ROLLBACK`。
- **已知工程边界与局限（诚实披露）**：
  1. `periods/settle-brackets` 当前按商家维度解析专属协议（`resolve_contract_override(conn, None, mid, ...)`），若同一商家旗下不同门店各自配置了差异化门店级协议，年度/月度回补暂未按门店拆分阶梯池。
  2. `_subset_match_withdrawals` 的回溯子集搜索设了 50,000 步上限，面对极大规模同主体待核销提现单时可能提前放弃自动凑单而返回 `UNMATCHED`（等待人工指定 `withdrawal_ids`）。
  3. `get_account_balance` 与 `get_audit_snapshot` 在账本条目极多时仍采用 SQL 读取并在 Python 端用 `Decimal` 求和（以保证精确十进制无浮点误差），未做预聚合物化视图缓存。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目严格使用 `Decimal` 与 `ROUND_HALF_UP` 算账；多税率商品与三方联合券按行权重分摊尾差闭合；`ORDER_ABORTED` 累计退满 100% 时直接对已有 `SETTLEMENT+REFUND` 账本求和取反确保五方净额精确归零；商家售后退款不扣骑手收入且五方和严格等于顾客实付/实退现金变动 | `money.py`: `to_dec`, `quantize`, `fmt`；`domain.py`: `allocate_proportional`, `compute_tax_and_lines_with_discounts`；`service_ext.py`: `SettlementRound2Mixin._apply_refund_in_tx` | 对 Round 1 契约样例（`125.90` 完单、`36.27` 取消）与两次 50% `ORDER_ABORTED` 部分退款断言五方净额全为 `0.00`，并通过 `smoke_public.py` |
| C2 | 三轮启动均通过 `CREATE TABLE IF NOT EXISTS` 与幂等 `ensure_column`（基于 `PRAGMA table_info`）执行非破坏性在线 SQLite 迁移，`_backfill_r1_columns` 自动回填老单抽成基数与 `order_lines.effective_*`，绝不删表清空老数据 | `schema.py`: `SCHEMA_VERSION`, `ensure_column`, `_backfill_r1_columns`, `init_schema` | 在同一临时 SQLite 文件上依次拉起 `snapshots/round1/app.py` → `snapshots/round2/app.py` → `workspace/app.py`（零 `/admin/reset`），验证老单 `O_R1` 完整保留且可发起部分退款、发票预览与封账跨期路由 |
| C3 | 高并发下单抢活动预算与账户提现均在 `BEGIN IMMEDIATE` 排他事务内串行校验（活动 `budget_used + budget_need <= budget_cap`、单次券 `ISSUED`、提现 `debt_balance == 0` 且 `amount <= available_balance`）；多资金池欠款由单一账本实时推导并在释放或 `debt/clawback` 时自动优先冲抵 | `service.py`: `SettlementService.create_order`；`service_r3.py`: `SettlementRound3Mixin.request_withdrawal`；`domain.py`: `get_merchant_debt_and_equity`, `get_entity_pool_state`；`service_ext.py`: `SettlementRound2Mixin.clawback_debt` | 10 线程并发抢 20 EUR 预算（每单耗 7 EUR）仅 2 单返回 200、8 单返回 409；10 线程并发从 156 EUR 账户各提 60 EUR 仅 2 笔成功、8 笔返回 409；`value-added/charge` 产生欠款后调用 `debt/clawback` 释放已到期订单自动结清 |
| C4 | 超额累进阶梯支持按最终有效净 GMV 回补差额；门店过户实现 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES`（含封账后释放时的零和 `TRANSFER_OUT`/`TRANSFER_IN` 中转分录 pair 与售后责任主体切换）；`periods/close` 强制校验单行五方守恒，`resolve_open_period` 将迟到/追溯分录自动顺延至首个未关账会计月 | `domain.py`: `progressive_fee_cumulative`, `compute_progressive_commission`, `resolve_open_period`, `resolve_liability_owner`；`service.py`: `SettlementService.release_settlements`；`service_r3.py`: `SettlementRound3Mixin.transfer_store`, `close_period`, `recalculate_rebates` | 跨 10,000 门槛大单退单后 `settle-brackets` 精准回补 `+80/+20/-100`；关账 `2026-01` 后晚到退款自动落入 `2026-02`，`ASSUME_LIABILITIES` 过户订单释放后两期均可正常关账且中转分录平台净额为 `0.00`；连续两次 `recalculate_rebates` 第二次调整列表为空 |
| C5 | 乱序到达的 `complete`/`cancel`（`PENDING_CREATE`）、`refund`（`PENDING_ORDER`）与银行水单（`UNMATCHED`）均支持暂存并在上游记录到达后自动汇合核销（含无指定 `withdrawal_ids` 时的子集自动凑单）；多步写事务接入 `check_stage_fault("FAIL_MID_SETTLEMENT")` 与 `atomic=true` 整批原子回滚 | `service.py`: `complete_order`, `cancel_order`, `create_order`；`service_ext.py`: `refund_order`；`service_r3.py`: `_subset_match_withdrawals`, `_retry_unmatched_statements`, `import_bank_statements` | 实测先到 `complete` 返回 202 后 `create` 自动汇合完单；`FAIL_MID_SETTLEMENT` 注入后订单保持 `CREATED` 零脏写；`atomic=true` 含负金额回单批次返回 400 且整批零落库；无指定单号回单自动命中 2 笔合计 `120.00` 提现单 |
