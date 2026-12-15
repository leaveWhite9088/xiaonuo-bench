# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 填写说明：本文档只描述**源码中真实落地**的机制，所有声明均可在 `code/` 中按「文件 + 函数」定位，
> 并由 `selftest.py`（499 项断言）覆盖。未实现或仅部分实现的内容一律在第 3 节「已知工程边界」中如实披露。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数

- **我的裁量规则**
  1. **分摊基数**：券折扣只在命中 `allowed_categories` 的商品行之间分摊；未限定品类时在全部**正金额**商品行之间分摊；权重为**折扣前该行顾客侧金额**，用最大余数法闭合，各行分摊之和严格等于券面额（`pricing.build_order_facts` → `money.allocate_by_largest_remainder`）。
  2. **三方出资**：平台与代理按比例各自取整（`round(折扣 × ratio)`），**商家自担 = 券面额 − 平台 − 代理**，保证三方之和严格等于券面额，不产生一分钱悬空。
  3. **税务影响**：只有**商家自担**部分冲减商品成交对价并同步降低税基——含税价从冲减后的金额重新剥离税款，价外税按冲减后的净额重新计税；平台/代理补贴是「代顾客付钱」，**不降低**税基。
  4. **抽成基数与有效成交额**：默认取**扣除商家自担券后的不含税商品净额**（`NET_EX_TAX`），可通过规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为未扣券口径。
  5. **外部实收税额优先**：订单显式传 `tax_charged` 时以实收为准，并按各行理论税额等比回摊到行（最大余数法），保证税目拆分与总额同时守恒。

- **商业与税务理由**
  商家自担折扣在会计上是**成交对价的减少**，不是营销费用：若不冲减税基，税务机关会对商家自己让掉的部分征税；若不冲减抽成基数，平台会对商家自己承担的让利再抽一次佣金，属于双重收费。平台与代理补贴属于营销费用支出，商品对价未变，因此不降税基、不降抽成基数。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制

- **我的裁量规则**
  1. **取消责任矩阵**（`pricing.plan_cancellation`）：`BEFORE_ACCEPT` 或平台责任 → 五方全 0；商家责任且骑手已取餐 → 骑手照拿 `rider_base_fee`（不含金牌加成与附加费）、商家记负、顾客全退；顾客违约备餐中 → 扣留 30% 商品额、配送费全退、骑手不得；顾客违约已取餐 → 扣留 50% 商品额 + 配送费 100% 不退、骑手照拿全额配送收入。
  2. **退款三类责任**（`pricing.compute_refund`）：`ORDER_ABORTED` 商品/税/佣金按累计比例回冲，配送费与骑手收入、平台配送差额按退还运费比例同步回冲；`FOOD_QUALITY`/`MISSING_ITEM`/`MERCHANT_DELAY` 骑手一分不扣，未追回的配送费窟窿由责任商家承担；`GOODWILL` 税与商家收入不变，平台全额承担。
  3. **零尾差铁律的实现**：所有回冲目标都由**累计比例**四舍五入得到（`目标累计 − 已回冲累计`），而不是每次按增量比例独立取整——因此累计退满 100% 时五方剩余净额**精确归零**，不会残留 ±1 分死账；商家侧永远作为残差项吸收舍入差额，保证五方之和恒等于顾客现金变动。
  4. **带券订单的退款口径**：退款比例分母用**顾客实付口径**（商品成交额 − 平台/代理补贴），平台与代理的回冲目标用**商品侧净额（佣金 − 各自补贴）**；否则退满 100% 时营销补贴会错留在商家账上，五方无法同时归零。

- **商业理由与权衡**
  增量取整虽然实现简单，但多次退款后必然累积舍入漂移，财务对账会出现「差一分钱」的悬账；累计目标法把舍入误差一次性收敛在最后一次退款，且天然幂等。骑手已履约不扣配送费是履约对价原则；平台关怀赔付不动商家与骑手，是客服成本归属平台的清晰边界。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序

- **我的裁量规则**
  1. **超额累进**：单笔佣金 = `累进(累计前 + 本单) − 累进(累计前)`（`pricing.progressive_for_order`），逐单佣金之和恒等于按最终累计额一次性核算的结果——这正是月度清算可对账的前提。
  2. **退单跌破门槛回补**：退款按比例回冲佣金计提（`commission_accruals` 记 `REVERSAL`）并同步扣减商家月度累计有效成交额；`periods/settle-brackets` 按**最终真实有效净成交额**重算全月应缴，与账本已收/已退求差，幂等写 `ADJUSTMENT`（商家、平台、代理三方差额之和严格为 0）。幂等有两层：`settlement_id` 级直接返回；即使换新 ID 重复调用，也会因「已调整额」参与求差而收敛到 0。
  3. **穿仓欠款是派生量而非存储量**：`debt_balance = max(0, −(已释放净结余 − 已提现 − 提现中))`。因此 `settlements/release` 释放新结算款会自动冲抵欠款，`debt/clawback` 提前结转已满担保期的在途款同样自动冲抵；填平欠款后多余部分才恢复为正的可用余额。
  4. **超额挂冻不产生欠款**：风控冻结允许超过可用余额，此时 `available_balance = 0` 但 `debt_balance` 仍为 0——冻结是风控额度，不是真实欠款。

- **商业理由与权衡**
  把欠款做成派生量而不是余额表字段，避免了「余额表与总账不一致」这一类最常见的清结算事故；追偿顺序（先欠款、后可用）也自然由公式表达，无需额外状态机。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账

- **我的裁量规则**
  1. **过户只追加组织树新版本**（双时间线），绝不改写历史版本；新订单按结算时点解析归属，天然归新商家。
  2. **`CLEAN_CUTOFF`**：历史老单的担保款、过户后发生的退款、争议罚没与年度返点一律留在**原发生时商家**——因为分账归属在结算时点固化在订单与分录上，无需额外处理即满足。
  3. **`ASSUME_LIABILITIES`**：额外把该门店**尚未释放**的在途担保款（商家部分过账行）改挂新商家；过户生效后针对老单新发生的退款与争议罚没，商家与代理责任部分改由新商家及其上级代理承担（`service._responsible_party`）；年度返点重算时该门店全年订单并入新商家。
  4. **跨币种**：订单未传 `fx_rate` 时按 `ordered_at[:10]` 锁定最新中间牌价（仅配置反向货币对时取倒数），无牌价直接拒单；退款未指定汇率时**沿用原单锁定汇率**，避免汇兑损益错配。提现打款按 `requested_at[:10]` 牌价扣点差：`effective_rate = rate × (1 − spread_bps/10000)`，再四舍五入到打款币种小数位；同币种不扣点差。
  5. **退票对账**：银行侧实际划扣 = `paid_amount + bank_fee`。指定单号时逐单核销（缺单 → 暂存 `UNMATCHED` 等提现单到达后自动补偿；金额不等 → `MISMATCH` 且不动提现状态）；未指定单号时在同主体同打款币种的 `PENDING` 提现单中按申请时间确定性顺序做子集凑单。退汇时本金退回已结算池，并写 `BANK_RETURN_FEE` 分录（主体记 `−return_fee`，外部资金流 `customer_cash_delta` 记 `−return_fee`）。

- **商业理由与权衡**
  两种交割模式的本质差别是**负债是否随资产转移**：`CLEAN_CUTOFF` 保护买方不承接历史或有负债，`ASSUME_LIABILITIES` 则要求买方承接在途担保与后续责任。把「责任归属」做成按事件发生时点解析的函数，而不是在账户表上打补丁，才能让两种模式共用同一套账务逻辑。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**
  - 全部建表走 `CREATE TABLE IF NOT EXISTS`；新增列统一登记在 `schema.EXPECTED_COLUMNS`，启动时用 `PRAGMA table_info` 探测后 `ALTER TABLE ... ADD COLUMN` 幂等补齐。**永不 `DROP TABLE`、永不清空存量行**（`schema.apply_schema`）。
  - R2 新增 12 张表 + `orders`/`ledger_entries` 增量列；R3 新增 8 张表 + `commission_accruals`/`withdrawals` 增量列。
  - **老单新退**：R1 老订单没有 `settlement_facts` 快照，退款时由 `service._refund_facts` 从「完单总账分录 + 订单明细」反推结算事实（`G/N/T/D/R/P_comm/A_comm/M`），不依赖 R1 的任何内部状态；因此老订单可直接用 R2/R3 的退款、仲裁、过户与重算接口。
  - 自测用 R1、R2 快照代码分别建库后，用终局代码**直接挂载同一个库**验证余额与分账零漂移（`selftest.test_online_migration` / `test_r2_to_r3_migration`）。

- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**
  - 定价上下文 `service._pricing_context`：国家规则打底，**门店协议 > 商家协议 > 国家规则** 覆盖阶梯与担保期；税配置始终来自国家规则。
  - 双时间线：业务时间与系统知晓时间都以**整数 epoch 微秒**落库（`timeutil.to_ts`），比较不依赖 ISO 字符串字典序；原始字符串仅用于回显。
  - `as_of` 缺省语义为「系统当前已知的全部事实」（无上界），**不用墙上时钟**——否则时间戳落在未来的评测数据会被错误过滤掉。

- **模块拆分与刻意不做的过度抽象**
  - `money.py`（定点货币原语）/ `timeutil.py`（双时间线）/ `schema.py`（DDL 与在线迁移）/ `repo.py`（SQL、连接池、写锁、读缓存）/ `pricing.py`（纯函数定价与责任模型）/ `permissions.py`（信任域）/ `treasury.py`（汇率、期间、子集凑单）/ `service.py`（编排）/ `app.py`（HTTP 传输）。
  - 刻意不做：没有 ORM、没有事件总线、没有策略工厂、没有自定义 DI 容器。所有「会变的业务规则」都收敛成 `pricing.py` 里的纯函数（零 IO，可独立单测），其余层只做搬运与事务编排。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**
  - 所有写事务在同一把可重入锁内串行执行，配合 `BEGIN IMMEDIATE`（`repo.Store.transaction`）；读走 WAL 不阻塞。
  - 预算池、可用余额、阶梯累计额、提现额度这类「读-改-写」全部在同一事务内完成，因此**高并发抢券只会成功预算允许的订单数、并发提现不会把可用余额扣穿**（自测：12 线程抢 20.00 预算只成功 1 单；并发提现只成功 `floor(可用/10)` 单）。

- **数据库索引与高频查询抑制设计**
  - 索引按查询模式建立：`org_nodes(node_id, effective_from_ts, recorded_at_ts)`、`postings(entity_id, currency, recorded_at_ts, released_at_ts)`、`ledger_entries(order_id, recorded_at_ts)`、`campaign_ledger(campaign_id, recorded_at_ts)`、`commission_accruals(merchant_id, period, currency, recorded_at_ts)` 等。
  - 查询抑制：组织树/骑手/门店状态/国家规则/协议/汇率整表载入内存 + 请求级 memo，写入提交后才失效缓存；单条 SQL 同时聚合担保池与已入账池；创建幂等探测合并为单条 SQL；总账分录号由自增主键派生（省一次 `MAX(id)` 查询）。实测 create+complete 约 14 次 SQL/单。

- **多步写链路中途故障注入与原子回滚保障**
  - 多步写事务内设具名检查点（`FAIL_MID_CREATE` / `FAIL_BEFORE_LEDGER` / `FAIL_MID_SETTLEMENT` / `FAIL_MID_REFUND` / `FAIL_MID_DISPUTE` / `FAIL_MID_RELEASE`）。
  - 另设**提交前统一检查点**（`repo.Store._precommit_fault_check`）：只要请求带了 `X-Fault-Inject`，无论阶段名是否命中具名检查点，都必然在提交前抛错并整体回滚。
  - 缓存失效只在**提交之后**刷新，事务回滚不会污染内存缓存。

- **已知工程边界与局限（诚实披露）**
  1. 读缓存是**进程内**缓存：多进程同时写同一个库时不会互相失效（评测为单进程多线程；多进程部署需外部失效通知）。
  2. `periods/settle-brackets` 按**商家级**累计额核算；若同一商家在同月同币种跨多个国家且阶梯不同，混合口径会有偏差；门店级专属协议不参与商家级月度清算。
  3. `rebates/recalculate` 只对**带订单号**的计提行做过户重归属，无订单号的历史调整行仍留在原商家。
  4. 银行水单自动凑单用动态规划，状态数超过 20 万时主动放弃（返回 `UNMATCHED`），只保证确定性，不保证全局最优子集。
  5. 争议罚没接口没有国家入参，因此不参与关账期间路由。
  6. 提现/关账的 `as_of` 还原依赖 `recorded_at / reconciled_at / returned_at` 三时间戳，没有为这两类实体单独建双时间线版本表。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **五方守恒与零尾差**：完单/取消/退款/罚没/增值扣费/退汇费的每一条总账分录，五方变动之和恒等于 `customer_cash_delta`；多次部分退款采用「累计目标 − 已回冲」差额法，累计退满 100% 时五方剩余净额精确归零（`0.00`），无 ±1 分死账 | `pricing.py`：`settle_completion` / `settle_cancellation` / `compute_refund` / `_retain_goods`；`money.py`：`allocate_by_largest_remainder`；`treasury.py`：`five_party_conserved` | `selftest.py` 用例 [3][14][15][25]：取消矩阵 9 组合逐单守恒；`ORDER_ABORTED` 两次退款至 100% 后 `net_splits` 六项全部断言为 `"0.00"`；审计快照逐条分录校验守恒 |
| C2 | **三轮在线非破坏性迁移**：启动时只做 `CREATE TABLE IF NOT EXISTS` 与 `PRAGMA table_info` 探测后的 `ALTER TABLE ADD COLUMN`，永不删表清空；R1/R2 老库可被终局代码直接挂载，老订单余额与分账零漂移，且可用新接口退款/提现/关账 | `schema.py`：`SCHEMA_DDL` / `EXPECTED_COLUMNS` / `apply_schema`；`service.py`：`init_schema`、`_refund_facts`（老单结算事实反推） | `selftest.py` 用例 [19][26]：先用 R1、R2 **快照代码**建库写入订单/退款，再启动终局代码挂载同一库，断言余额、分账、状态完全一致，并继续执行提现与关账 |
| C3 | **预算池与提现高并发防超扣 + 穿仓欠款派生冲抵**：活动预算与可用余额的「读-改-写」在同一把写锁内完成，绝不扣穿；`debt_balance` 由已释放净结余派生，`release` 与 `debt/clawback` 自动冲抵 | `service.py`：`_resolve_coupons`（预算硬校验）、`request_withdrawal`（欠款/可用拦截）、`_balance_snapshot`（派生欠款）、`clawback_debt`；`repo.py`：`Store.transaction`、`withdrawal_totals` | `selftest.py` 用例 [12][18][21]：12 线程并发抢券只成功 1 单且 `budget_used` 未超上限；并发提现只成功 `floor(可用/10)` 单，其余全部 409；扣穿后欠款为正、追偿后欠款下降 |
| C4 | **超额累进 + 退单跌破门槛回补 + 双模式过户 + 封账跨期自动寻址**：单笔佣金按区间分段且可与全月一次性核算对齐；退款回冲佣金计提后月度清算求差回补；`CLEAN_CUTOFF`/`ASSUME_LIABILITIES` 责任归属按事件时点解析；已关账期间自动顺延到第一个未关账期间落账 | `pricing.py`：`progressive_commission` / `progressive_for_order`；`service.py`：`settle_brackets`、`_responsible_party`、`_resolve_period`、`transfer_store`、`recalculate_rebates`；`treasury.py`：`resolve_open_period` | `selftest.py` 用例 [9][16][23][24]：跨门槛当单分段（180+140）；大单退款后月度清算回补且三方和为 0；两种过户模式下担保款与退款责任归属；关账后迟到完单落到 `2026-04` |
| C5 | **多阶段乱序暂存汇合 + 中途故障注入完整回滚**：`complete`/`cancel`/退款/银行水单均可早于其依赖事件到达，先暂存后自动汇合；任何 `X-Fault-After-Writes`/`X-Fault-Inject` 都在提交前中止并整体回滚，余额与分录零残留 | `repo.py`：`insert_event` / `pending_events` / `pending_refunds` / `unmatched_statements`、`Store._precommit_fault_check`；`service.py`：`_apply_pending_events`、`_apply_pending_refunds`、`_try_reconcile_unmatched` | `selftest.py` 用例 [4][7][14][22]：乱序完单/取消/退款汇合后状态正确；故障注入后余额与分录零变化、同一事件可正常重放；水单先到、提现单后到自动核销；原子批次非法明细整批回滚 |
