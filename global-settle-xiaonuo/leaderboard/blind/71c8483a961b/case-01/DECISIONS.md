# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文件由选手 `<ANONYMOUS_CANDIDATE>` 在三轮（38 接口）收尾时如实填写；第 4 节的 5 条核心声明均可在沙盒源码中直接定位核验。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 计税一律用 `Decimal` 逐行计算：`INCLUSIVE` 按 `line_amount × rate/(1+rate)` 剥离，`EXCLUSIVE` 按 `line_amount × rate` 计税并允许显式 `tax_charged` 覆盖（此时按各行 computed 税额比例分摊尾差）。
  2. 优惠券总折扣 `D` 拆成平台/代理/商家三方份额 `P/A/M`（`P+A+M=D`）。**只有商家自担份额 `M` 冲减商品成交对价**，因此只有 `M` 按行原价占比分摊并降低税基；`P/A` 视为代顾客付款，不降低税基。
  3. 抽成基数默认 = **扣除商家自担券后的不含税商品净额**（`net_goods`）；若规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 则切换为原始不含税净额。
  4. 尾差闭合：分摊使用“最大权重行吸收尾差”，保证各行分摊之和严格等于券面折扣。
- **商业与税务理由**：商家自担折扣是成交对价的减少，理应同步降低增值税/所得税税基；平台与代理补贴本质是代付，不改变商家成交对价，故只影响出资方净额，不影响商家税基与抽成基数。这样既符合“折扣谁出谁承担”的商业直觉，也避免平台/代理补贴被误当作商家收入。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. 取消：`BEFORE_ACCEPT` 或 `PLATFORM` 责任 → 五方全零并退回券与活动预算；`MERCHANT` 且 `RIDER_PICKED_UP` → 骑手拿 `rider_base_fee`、商家记等额负；`CUSTOMER` 按 `PREPARING` 30% / `RIDER_PICKED_UP` 50% 留存商品额，配送费分别全退/全留。
  2. 退款：`ORDER_ABORTED` 按累计退还比例轧差回冲商品/税/佣金，骑手配送费按**退还运费比例**同步扣回；`FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY` 商家责任，**骑手一分不扣**，未追回的配送费窟窿由商家承担；`GOODWILL` 全部由平台承担（商家收入与税不变）。
  3. 零尾差：所有退款/取消分录都以“顾客实付现金变动”为锚，商家差额用残差倒挤；当累计退满 100% 时五方剩余净额精确归零。
- **商业理由与权衡**：责任归属决定损失承担方；用累计比例而非单笔绝对值，保证多次部分退款可叠加且不超退（超退返回 409）。残差倒挤牺牲了“商家净额=净货-佣金”的直观公式，但换取了任何输入下五方严格守恒，优先满足财务红线。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. 自 Round 2 起阶梯抽成采用**超额累进分段**：前序有效净额 `prior` 与本单有效净额 `current` 跨档拆分，各段适用各自费率。
  2. 有效净成交额 = `Σ(net_goods - refunded_net)`，退款逐笔累计并回写订单，因此退单会实时拉低阶梯基数。
  3. 月度清算按全月最终有效净额一次性重算佣金，与账本已收/已退佣金的差额生成幂等 `ADJUSTMENT` 分录（商家/平台/代理三方差额之和为 0）。
  4. 穿仓：退款/罚没/增值扣费使净结余为负时自动转入 `debt_balance`，`available_balance` 恒 `>= 0`；释放与 `debt/clawback` 均**优先冲抵欠款**，填平后多余部分才恢复为正可用。
- **商业理由与权衡**：超额累进比全额累进更公平，但需要月度回溯回补才能纠正“月中享受低档、月末大额退款跌破门槛”的错位；用幂等 `settlement_id` 保证重复清算不重复记账。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. `CLEAN_CUTOFF`：仅 `effective_from` 之后的新订单归新商家；历史在途担保款、售后退款、争议扣罚、年度返点一律归发生时商家。
  2. `ASSUME_LIABILITIES`：额外把该门店**尚未释放（PENDING）**的历史在途款与对应总账分录的归属改为新商家；过户后新发生的退款/争议责任改由新商家（及其上级代理）承担；年度返点核算把该门店全年订单并入新商家。
  3. 跨币种提现：`effective_rate = rate × (1 - spread_bps/10000)`，按打款币种小数位定点；同币种不扣点差。
  4. 退汇：无论提现单处于 `PENDING` 还是 `RECONCILED`，本金退回已结算资金池（分别回冲 `pending_withdrawal` / `withdrawn_total`），另按原结算币种扣 `return_fee` 并写 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：两种交割模式对应“净资产切割”与“承债整体收购”两类真实并购合同；归属切换以事件发生时间与 `effective_from` 比较为准，避免“事后改账”。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - `schema.py::init_schema` 统一采用 `CREATE TABLE IF NOT EXISTS` + `PRAGMA table_info` 探测 + `ALTER TABLE ... ADD COLUMN` 补列，**绝不 DROP/清表**；三轮新增表（campaigns/coupons/contracts/refunds/disputes/value_added_charges/fx_rates/store_transfers/withdrawals/bank_statements/closed_periods/rebate_* 等）在启动时幂等创建。
  - 订单/结算表通过补列获得 `terms`、`commission_*`、`refunded_*`、`components` 等字段；老订单缺失 `components` 时由 `growth.py::_refund_components` 从 `splits + delivery_pricing` 回退推导，保证老单可退款。
  - 已实测 `Round1 快照 → Round2 快照 → Round3 终局` 在同一 SQLite 文件上连续启动、老数据与老单退款/释放/快照全兼容（见 `draft/test_chain.py`）。
- **动态规则与协议覆盖**：协议优先级 **门店协议 > 商家协议 > 国家规则**（`engine.py::_resolve_terms`）；规则按 `effective_from/effective_to` 时间窗命中；订单落库时固化 `terms`（tiers + delay + 来源 + 券分摊行），避免后续规则变更影响历史单。
- **模块拆分与刻意不做的过度抽象**：
  - `money.py`（Decimal 定点）、`billing.py`（计税/累进/分摊纯函数）、`schema.py`（DDL/迁移）、`engine.py`（交易与清结算）、`growth.py`（营销/售后/争议/欠款/清算）、`reporting.py`（报表）、`treasury.py`（资金/汇率/过户/提现/关账/返点/审计）、`app.py`（薄 HTTP 层）。
  - 刻意不做：未引入 ORM / 未抽象通用“事件总线”（乱序暂存用一张 `pending_events` 表即可，避免过度设计）；未做分布式锁（单库 `BEGIN IMMEDIATE` 已足够）。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写路径统一走 `db.DatabaseManager.transaction()`（`BEGIN IMMEDIATE`），对活动预算（`budget_used` 原子自增）、提现（先算 `available` 再原子加 `pending_withdrawal`）、退款/罚没均在一个事务内完成；实测 20 线程并发提现 30 笔仅 7 笔成功、可用余额不穿负。
- **数据库索引与高频查询抑制设计**：对 `orders(merchant_id, period_month, status)`、`settlements(funds_stage, country)`、`ledger_entries(order_id / party / currency)`、`contracts(target_id, target_type)`、`fx_rates(pair, date)`、`closed_periods(country, period)` 等建立索引；余额由总账汇总而非维护冗余余额表，避免双写不一致。
- **多步写链路中途故障注入与原子回滚保障**：`db.py` 的 `TrackedCursor` 统计写次数并响应 `X-Fault-After-Writes`；业务侧在结算/创建/释放/对账中途调用 `check_stage_fault(...)`；任何异常由事务上下文 `ROLLBACK`，实测提现、批量水单（atomic）、返点重算中途故障均完整回滚。
- **已知工程边界与局限（诚实披露）**：
  1. 汇率牌价需人工 `fx-rates/upsert` 维护，未接入外部牌价源。
  2. 银行水单“自动凑单”用精确子集和 DP，条数极多时复杂度上升（实际提现单量级可接受）。
  3. 争议扣分录的国家归属由主体注册国推导；跨国的代理/骑手主体若未在组织树注册则按 `riders.country` 兜底。
  4. 未实现真实银行网关与消息队列，乱序/幂等以 `pending_events` + `order_events` 表模拟。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目总账五方守恒：每笔 `ledger_entries` 满足 `merchant+platform+agent+rider+tax == customer_cash_delta`；多税率逐行计税，多次部分退款按累计比例轧差，退满 100% 五方精确归零 | `engine.py::_insert_ledger`（唯一总账入口）、`engine.py::_apply_complete` / `_apply_cancel`；`billing.py::compute_tax_ex`；`growth.py::_apply_refund`（ORDER_ABORTED 累计比例 + 100% 归零、GOODWILL 平台全担、商家责任骑手不扣） | `draft/test_r1_regress.py`、`draft/test_r2.py::test_refund_reasons`（退满 100% 后余额归零与五方守恒断言） |
| C2 | 三轮在线 SQLite 非破坏性迁移：`CREATE IF NOT EXISTS` + `PRAGMA table_info` 补列，绝不删表；老结算缺 `components` 时回退推导，老单可退款/释放/快照 | `schema.py::init_schema` / `_existing_columns`；`growth.py::_refund_components` | `draft/test_chain.py`（R1→R2→R3 同库连续升级，R1 老单在 R2/R3 下退款与释放成功） |
| C3 | 活动预算池与提现高并发防超扣、穿仓欠款冲抵：预算/可用余额原子扣减，`available_balance` 恒非负；释放与追偿优先冲抵 `debt_balance` | `engine.py::_consume_coupons`（budget_used 原子占用 + 409 超支）；`engine.py::_available_and_debt`；`treasury.py::request_withdrawal`（debt>0 或超额 409）；`growth.py::clawback_debt` | `draft/test_r2.py::test_coupon_budget`、`draft/test_r3.py::test_withdrawal_concurrency`（20 线程并发仅 7 笔成功且不穿负）、`test_debt_clawback` |
| C4 | 超额累进阶梯回补、双模式门店过户与封账期自动寻址重算 | `billing.py::progressive_commission_segment`；`growth.py::settle_brackets`；`treasury.py::transfer_store`、`engine.py::_route_period`、`treasury.py::recalculate_rebates` | `draft/test_r2.py::test_progressive_and_refund`（跨档分段 + 退单跌破门槛回补 40/10/-50）、`draft/test_r3.py::test_transfer`、`test_period_and_rebate` |
| C5 | 多阶段乱序事件暂存汇合与中途故障注入完整回滚：complete/cancel/refund 早于 create 先暂存，create/完单后自动依序汇合；批量水单 atomic 与多步结算中途故障全回滚 | `engine.py::_stash_event` / `_drain_pending` / `pending_events`；`db.py::TrackedCursor` + `check_stage_fault`；`treasury.py::import_bank_statements`（atomic + `FAIL_MID_RECONCILIATION`） | `draft/test_r1_regress.py`（乱序暂存）、`draft/test_r2.py::test_refund_reasons`（先退后完自动回冲）、`draft/test_fault3.py`（提现/对账/返点故障全回滚） |
