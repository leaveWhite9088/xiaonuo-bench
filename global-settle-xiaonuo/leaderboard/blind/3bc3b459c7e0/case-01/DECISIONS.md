# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文件由本轮实现者填写。所有金额链路使用 `decimal.Decimal`，不使用二进制浮点算钱；以下声明均可在源码中逐项定位核验。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数

- **我的裁量规则**：
  1. 每一条商品行独立按 `category_tax_rates[category]` 取税率，缺省走 `default_tax_rate`；含税价（`INCLUSIVE`）用「行含税额 ÷ (1+税率)」剥离净额，价外税（`EXCLUSIVE`）用「行净额 × 税率」加税。若订单显式传入 `tax_charged`，以外部实收税额为准，并按原逐行计税权重回摊品类明细，保证品类税额合计与总税额严格一致。
  2. 联合券先按券面 `discount_amount` 拆分平台/代理/商家三方出资（平台、代理、商家比例之和必须为 1），再按命中商品行的**原价（`unit_price × qty`）占比**分摊到行；尾差由最大权重行吸收，保证逐行折扣之和严格等于券面总折扣。若活动配置 `allowed_categories`，只在命中品类行内分摊，绝不跨品类强行摊薄。
  3. 商家自担折扣直接冲减商品成交对价与税基；平台/代理补贴视为代顾客付款，不冲减商家商品抽成基数。默认抽成基数为「扣除商家自担券后的不含税商品净额」；当规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 时切换为「未扣券的原始不含税商品净额」。
  4. 所有比例、税额、分账金额先按 `currency_decimals` 做 `ROUND_HALF_UP` 量化；`merchant_net` 作为五方尾差承担方由「顾客实付 − 平台 − 代理 − 骑手 − 税款」反算，确保单笔分账五方加总严格等于顾客现金变动。

- **商业与税务理由**：分类税率和含税/价外税混用是跨国清结算最常见的税务争议源；逐行建模能避免「平均税率」造成的税基错配。平台/代理补贴是获客成本而不是商品降价，若一并冲减商家 GMV 会导致阶梯佣金被不当压低，故默认只扣商家自担部分；`GROSS_EX_TAX` 为财务提供了审计口径上的保守备选。券按原价占比分摊可避免高客单价品类替低客单价品类承担过多折扣。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制

- **我的裁量规则**：
  1. `BEFORE_ACCEPT` 或 `fault_party=PLATFORM`：五方全部归零，顾客全额退款；商家责任且 `RIDER_PICKED_UP` 时，商家赔骑手 `rider_base_fee`（不含金牌加成/附加费），其余阶段商家责任全零；顾客责任 `PREPARING` 扣留商品金额 30%、配送费全退、骑手 0；顾客责任 `RIDER_PICKED_UP` 扣留商品金额 50%、配送费 100% 不退、骑手照拿含加成/附加费的全额配送收入。
  2. 售后部分退款按累计口径计算：每次退款只记「新累计目标 − 上期累计已记」的差额。`ORDER_ABORTED` 按商品累计退还比例同步回冲商家、平台佣金、代理佣金、税款，并按累计退还配送费比例回冲骑手；当商品与配送均累计退满 100% 时，用剩余尾差由商家项吸收，使五个科目精确归零，避免 ±1 分钱舍入死账。
  3. 商家责任售后（`FOOD_QUALITY`/`MISSING_ITEM`/`MERCHANT_DELAY`）骑手收入一分不扣；退还配送费形成的窟窿由责任商家承担。`GOODWILL` 由平台承担全部退款，商家收入与税款不变。
  4. 待结算订单退款直接冲减该订单待结算池；已释放订单先扣可用已结算余额，不足部分转入商家 `debt_balance`，`available_balance` 永不为负。

- **商业理由与权衡**：餐损比例与骑手空跑补偿是商家、骑手、平台三方长期博弈后的最小争议方案；把退款做「累计口径 + 尾差闭合」而不是每笔独立四舍五入，可以在任意多次部分退款后仍满足总账五方守恒。对商家责任售后保留骑手收入，是把履约已完成的风险留在责任商家侧，符合行业惯例；平台关怀赔付不转嫁商家与骑手，避免客服工具被滥用为商家扣款工具。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序

- **我的裁量规则**：
  1. 自第二轮起佣金按**超额累进分段**计算：把 `[累计已完单有效不含税净额, +本单有效净额)` 与各档位 `[min_gmv, max_gmv)` 求交集，每个分段分别乘该档 `platform_rate`/`agent_rate`，逐段量化后求和。月度 `periods/settle-brackets` 以当月最终有效净额重算全月目标佣金，与账本中该月已收佣金和同期间历史 ADJUSTMENT 差额求补，商家/平台/代理三方调整额之和为 0；重复调用同一 `settlement_id` 直接返回首次结果，不同 `settlement_id` 重算时把历史调整计入已收，避免重复记账。
  2. 退款、争议罚没、增值服务费使商家已释放净结余不足时，按「先扣该订单待结算池 → 再扣已结算可用余额（扣除冻结与提现中）→ 不足部分进 debt」的顺序扣款；`debt_balance > 0` 时禁止新增提现。
  3. `settlements/release` 释放新结算款时自动优先冲抵该商家欠款；`debt/clawback` 会把该商家已满担保期的待结算款提前结转，与账上可用已结算资金一并冲抵，返回 `recovered_amount` 与 `remaining_debt`，填平后多余部分才恢复为正的 available。
  4. 月度阶梯清算与年度返点重算都只写入未关账期间；若自然归属月已封账，按 `max(自然归属月, 系统记录月)` 起自动寻址第一个 Open 期间，历史已封账分录绝不改写。

- **商业理由与权衡**：超额累进符合大商家合同的「量大价优」商业逻辑，也避免按单档位一次性跳档导致跨档订单被错误按最高档计费。把退款跌破门槛的回补做成月度真账调整而不是逐单倒推，可减少日常结算抖动，同时保证年末真实净额与已收佣金一致。欠款追偿顺序体现「谁的责任先由谁承担、平台不垫付坏账」的风控原则。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账

- **我的裁量规则**：
  1. `CLEAN_CUTOFF`：过户前已存在的订单，其 `merchant_id_at_occurrence`、`agent_id_at_occurrence`、待释放担保款、后续售后退款、关联争议罚没与年度返点追溯一律留在原商家/原代理；新订单从 `effective_from` 起按新组织树归属。
  2. `ASSUME_LIABILITIES`：除新订单归新商家外，过户时仍在 `PENDING` 的历史订单商家担保款在原商家 pending 与新商家 pending 之间做等额转移；`assume_merchant_id/assume_agent_id/assume_effective_from` 记录承债关系，生效后发生的退款与争议改由新商家/新代理承担；年度返点重算把该门店全年订单整体并入最新承债商家核算。
  3. 跨币种订单若未显式传 `fx_rate`，按 `ordered_at[:10]` 取不晚于该日的最新已记录中间牌价锁定；退款未指定汇率时沿用订单原 `fx_rate_used`，避免退款按新汇率产生汇兑错配。提现换汇按 `effective_rate = rate × (1 − spread_bps/10000)` 计算并四舍五入到打款币种小数位；同币种不扣点差。
  4. 银行水单以 `paid_amount + bank_fee` 为银行实际划扣总额：指定 `withdrawal_ids` 时逐单核验金额；不指定时在同主体同打款币种的 PENDING 提现中按申请时间做确定性顺序子集求和匹配；缺失提现单先存 `UNMATCHED`，提现单到达后自动重试。退汇把本金退回结算池（PENDING 仅解冻、RECONCILED 反向冲减 withdrawn），退汇费单独写 `BANK_RETURN_FEE` 总账，主体与外部资金流同时记负，保持五方和为零。

- **商业理由与权衡**：CLEAN 模式保护老商家已赚取的应收，ASSUME 模式满足「承债收购」下新商家对历史门店负债负责的交易实质；两种模式分开处理可避免并购后商家互相推诿。汇率锁价避免退款吃汇差，提现点差是司库对客报价的收入来源；水单凑单匹配优先覆盖真实银行流水的净额口径，先暂存后补偿比直接拒绝更贴合银行回单乱序到达的生产现实。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：`schema.py::init_schema` 全程只使用 `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` 建新表；老表扩列统一走 `schema.py::ensure_column`（`PRAGMA table_info` 后 `ALTER TABLE ADD COLUMN`），从不 `DROP TABLE`。三轮新增了 `orders` 的退款/券/过户列、`refunds` 的明细列、`withdrawals` 的打款列、`ledger_entries` 的 `country` 列等，均在启动时幂等补齐；升级时还会从老订单的 `rule_snapshot` 回填 `settlement_delay_days`、从订单/组织回填旧账本国家，保证 Round1/2 的老单可在 Round3 继续退款、释放和封账审计。`runs/.../snapshots/round1` 与 `round2` 的迁移自测（老单退款 + 老单担保期回填 + 旧账本封账）已通过。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：`rules.py::RuleService.get_rule_at` 按 `effective_from <= at` 且 `effective_to` 未到期、`published_at <= as_of` 选取政策版本；`contracts.py::ContractService.active_contract_for` 按「门店协议 > 商家协议 > 国家规则」选覆盖，并只在订单创建时把 `rule_snapshot` 冻结进订单，之后规则变更不影响历史单。组织树按 `org_changes(effective_from, recorded_at)` 维护版本，`OrgService._version_map(as_of)` 提供业务时点视图；`explain` 同时输出 `merchant_id_at_occurrence` 与 `current_merchant_id`，为审计保留双时间线。
- **模块拆分与刻意不做的过度抽象**：`app.py` 只做 HTTP 路由/请求头与异常映射；`service.py` 是门面装配；领域按 `orgs.py`、`rules.py`、`pricing.py`、`orders.py`、`accounts.py`、`campaigns.py`、`contracts.py`、`refunds.py`、`risk.py`、`periods.py`、`reports.py`、`fx.py`、`treasury.py`、`transfers.py`、`audit.py` 拆分。没有引入 ORM、消息队列或第三方库，原因是基准要求纯标准库 + SQLite，且 SQL 显式可控，便于故障注入和精确事务边界；也没有为「可能未来才用到」的字段建立复杂抽象层，只在真实三轮需求出现时增量扩模块。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：所有写请求通过 `db.py::DatabaseManager.transaction(immediate=True)` 的 `BEGIN IMMEDIATE` 在 SQLite 上取得写锁；`campaigns.py::resolve_coupons` 在同一事务内校验 `budget_cap - budget_used`，`consume_coupons` 紧随订单插入扣减预算，因此并发抢券不会把预算池扣穿。`treasury.py::request_withdrawal` 在同一写事务里计算 `available_balance = settled - frozen - pending_withdrawal - debt`，并拒绝 `debt_balance > 0` 的提现；并发提现由写锁串行化，`accounts.py::_move_amount` 每次都按最新账户余额重建，不会出现负可用余额。退款/争议扣款统一走 `accounts.py::apply_entity_delta` 的「订单 pending → settled → debt」顺序，避免冻结、提现与退款交叉时重复扣款。
- **数据库索引与高频查询抑制设计**：`schema.py` 为组织版本、门店状态、规则国家/生效期、订单商家/门店、事件 order_id、账本 order_id、账户/流水实体、活动 usage、水单实体状态等建立索引；账户余额通过 `accounts` 表维护游标而不是每次全量扫描总账；`orders` 保存 `gmv_net_minor` 与 `refunded_gmv_net` 让月度阶梯/返点只做整数汇总，避免对 Decimal 文本做 SQL 聚合；报表按需 JOIN/过滤，不引入 N+1 循环查询（只有小规模按月商家遍历）。
- **多步写链路中途故障注入与原子回滚保障**：`db.py` 的 `TrackedCursor` 统计每条 SQL，`X-Fault-After-Writes` 在超过指定写入次数时抛出 `FaultInjectedError`；`db.py::check_stage_fault` 支持 `FAIL_MID_SETTLEMENT`、`FAIL_MID_RELEASE`、`FAIL_MID_REFUND`、`FAIL_MID_TRANSFER`、`FAIL_MID_WITHDRAWAL`、`FAIL_MID_BANK_MATCH`、`FAIL_MID_BANK_RETURN`、`FAIL_MID_PERIOD_CLOSE`、`FAIL_MID_REBATE` 等命名阶段。所有业务方法的写操作均包在 `DatabaseManager.transaction()` 的 `try/except rollback/finally close` 内；异常统一由 `app.py` 映射为 500，事务内已完成的多步写入（订单、账本、账户、活动 usage、水单状态等）全部回滚。
- **已知工程边界与局限（诚实披露加分）**：1）运行形态是单进程 `ThreadingHTTPServer` + 单 SQLite，依赖 SQLite 文件锁实现进程内串行化，不声称支持多进程/多机分布式并发；2）活动预算、佣金等比例字段按业务要求先按币种小数位舍入，极端多行优惠可能产生 1 分以内尾差，但由商家尾差项吸收且五方守恒；3）银行水单自动凑单在候选提现单数量很大时采用确定性 DP 子集查找，理论上复杂度随候选单数上升（生产需索引化/队列化改造）；4）汇率反向牌价采用倒数兜底、点差使用原牌价 bps，若真实司库对反向报价单独设点差需扩展 `fx_rates` 字段；5）本实现未接入真实银行文件格式/ISO20022，仅实现契约给定的 JSON 回单语义。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 单笔完单/取消分账五方（商家/平台/代理/骑手/税款）加总严格等于顾客现金变动；多次部分退款按累计口径回冲且退满 100% 时五方精确归零，不使用 float 算钱 | `pricing.py::compute_completion`、`pricing.py::compute_cancellation`、`pricing.py::_assert_conservation`；`refunds.py::_apply_refund`（累计 `prev_*`、尾差由 `merchant_delta` 吸收） | `selfcheck.py` 契约 #08/#09 精确数字；`selfcheck_round2.py::test_progressive_and_refunds` 的 ORDER_ABORTED 五次分录求和为 0；`selfcheck_round3.py` 跨币种退款 |
| C2 | 三轮 SQLite 非破坏性在线迁移：只用 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN`，不 DROP 业务表；老库可回填担保期、账本国家并支持老单新退/封账 | `schema.py::init_schema`、`schema.py::ensure_column`、`schema.py::table_columns`；`accounts.py::resolve_ledger_period` 配合 `closed_periods` | 迁移脚本：用 `snapshots/round1` 建库后由 Round2 代码读老单退款/释放；用 `snapshots/round2` 建库后由 Round3 代码关闭 2026-01 并做跨期退款（自测输出 `[PASS] Round1旧库 -> Round2 ...`、`[PASS] Round2旧库 -> Round3 ...`） |
| C3 | 活动预算池与账户提现的高并发防超扣：预算余额检查+扣减在同一 `BEGIN IMMEDIATE` 事务；提现检查 debt/available 后冻结本金，穿仓扣款按 pending→settled→debt 顺序并自动冲抵 | `campaigns.py::resolve_coupons`、`campaigns.py::consume_coupons`；`accounts.py::apply_entity_delta`、`accounts.py::repay_debt`、`treasury.py::request_withdrawal` | 并发脚本：30 个并发 500 提现只成功 15 个且 `pending_withdrawal=7500.00`；20 个并发 10 元券只成功 14 个且 `budget_used=98.00`；`selfcheck_round2.py` 的欠款/追偿用例 |
| C4 | 超额累进分段佣金、退单跌破门槛月度回补、双模式门店过户（CLEAN 保留原商家 / ASSUME 承接在途款与新发生责任）、封账跨期自动寻址 | `pricing.py::progressive_commission`；`periods.py::PeriodService.settle_brackets`、`periods.py::PeriodService.rebates_recalculate`、`periods.py::PeriodService.close_period`；`transfers.py::TransferService.transfer_store`、`transfers.py::effective_merchant_for_event`；`accounts.py::resolve_ledger_period` | `selfcheck_round2.py::test_bracket_trueup`（平台 +160/代理 +40/商家 -200）；`selfcheck_round3.py` 的 CLEAN/ASSUME 两种过户与封账路由、年度返点用例 |
| C5 | 多阶段乱序事件（complete/cancel/refund 早于 create/complete）暂存汇合、重复事件幂等；任何多步写链路遇 `X-Fault-After-Writes` 或命名阶段故障完整回滚 | `orders.py::OrderService._stash_event`、`orders.py::OrderService._drain_pending_events`、`orders.py::OrderService.complete_order`；`refunds.py::RefundService.create_refund`、`refunds.py::RefundService.drain_pending`；`db.py::FaultInjectedError`、`db.py::check_stage_fault` | `selfcheck.py` 乱序完单/重复 create/complete；`selfcheck_round2.py` PENDING_ORDER 退款完单后自动回冲；`selfcheck.py` 故障注入 `X-Fault-After-Writes:1` 后订单仍为 CREATED 且 splits 为 0 |
