# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数

- **裁量规则**：所有金额、税率、汇率和比例均使用 `Decimal` 十进制字符串运算，并按币种小数位做 `ROUND_HALF_UP`。多行优惠按 eligible 行原价占比用最大余数法分摊，保证行分摊合计严格等于券面额。商家自担券冲减商品成交价并相应重算含税价内税或价外税税基；平台、代理券视为代顾客付款，不降低商家有效成交额。默认抽成基数为扣除商家自担券后的不含税净额，规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 时切换为券前不含税 gross 基数。平台和代理补贴分别冲减其最终科目，五方合计仍等于顾客实付。
- **商业与税务理由**：商家折扣是真实对折让，必须降低计税基数；平台/代理补贴没有改变商家商品对价，不应凭空减少商家佣金基数。最大余数分摊避免尾差落到某一品类或某一方。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制

- **裁量规则**：`BEFORE_ACCEPT` 或平台责任取消五方为零；商家责任且骑手已取餐时，商家记 `-rider_base_fee`、骑手记 `+rider_base_fee`，形成零和内部赔付。顾客备餐中取消留存 30% 商品额，骑手取餐后取消留存 50% 商品额且配送费不退；留存商品按品类税率剥离税款并正常抽成。售后 `ORDER_ABORTED` 同步按比例回冲商家、税、佣金和骑手配送收入；商家责任类售后不扣骑手，未追回的配送费由责任商家承担；`GOODWILL` 全部由平台承担。累计退满时直接以原单分录的精确负值轧差，确保五方剩余净额归零。
- **商业理由与权衡**：取消责任按履约阶段和违约方划分，避免把商家餐损或骑手空跑成本转嫁给无责方。多次部分退款用累计可退额度与最大余数法控制超退和尾差。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款追偿顺序

- **裁量规则**：第 2 轮起佣金按超额累进分段计算，分段边界为 `[min_gmv, max_gmv)`。当月有效 GMV 扣除已 applied 退款的 GMV 冲减额。月度 `periods/settle-brackets` 按最终有效 GMV 从零重算全月应缴佣金，与账本已收/退佣金求差并生成幂等 `ADJUSTMENT`。账户 `debt_balance` 由已释放净额扣除 pending withdrawal 与 withdrawn total 后的负缺口推导，`available_balance` 再扣除冻结且最低为零；释放和 clawback 通过结转 pending 资金自然优先填平负缺口。
- **商业理由与权衡**：超额累进比单档费率更符合大商家合同；按月真实净成交额回补可防止月底退单导致低费率被永久占用。欠款不单独伪造资金，而是由同一账本净额推导，减少表间不一致。

### 1.4 门店双模式过户交割与跨币种点差/退票对账

- **裁量规则**：`CLEAN_CUTOFF` 仅切换过户后新订单归属，历史订单退款、争议和返点继续归发生时主体。`ASSUME_LIABILITIES`  additionally 将未释放担保分录改挂新商家/新代理，过户后历史订单的新退款和争议由新主体承担；退款会产生旧主体与新主体之间的零和 `LIABILITY_TRANSFER`，保证老单收入也被完整冲回。跨币种订单未显式传汇率时，按不晚于下单日且当时已记录的牌价锁定；退款未单独传汇率时沿用原单。提现打款使用 `rate * (1 - spread_bps/10000)`。退汇只调整 withdrawal 状态与账本费用，本金通过撤销 pending/withdrawn 占用恢复。
- **商业理由与权衡**：清白切割与承债收购的法律责任不同，不能用一种归属规则覆盖。点差只在跨币种提现打款时收取，避免对同币种资金重复收费。

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 Schema 策略**：`schema.py::init_schema` 依次执行 `DDL`、`ROUND2_DDL`、`ROUND3_DDL`，全部为 `CREATE TABLE/INDEX IF NOT EXISTS`；既有表只通过 `ensure_columns` 做 `ALTER TABLE ADD COLUMN`。启动时把已释放老订单的账本 `funds_stage` 幂等补为 `RELEASED`。全程不删表、不重建、不清空。`self_test_round2.py::test_r1_migration_and_old_refund` 直接构造仅含 R1 Schema 的 SQLite 文件，启动 R3 服务后验证老单仍可解释并完成全额退款。
- **动态规则与协议覆盖**：国家规则按业务生效时间与 `published_at` 双时间筛选；门店协议优先于商家协议，商家协议优先于国家规则。组织归属查询使用生效时间与知晓时间共同约束，订单创建额外记录 `merchant_id_at_occurrence` / `agent_id_at_occurrence`，支持过户后的历史归属解释。
- **模块拆分**：`app.py` 只做 HTTP 路由和错误映射；`service.py` 负责 R1 组织、订单、结算、释放与解释；`round2.py` 负责营销、合同、退款、争议、追偿和报表；`round3.py` 负责汇率、过户、提现对账、关账、返点和审计；`schema.py` 集中管理非破坏性迁移；`money.py` 集中十进制金额与分摊；`db.py` 保留请求级故障注入和事务边界。没有引入对象关系映射或外部依赖。

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣**：所有写请求使用 SQLite `BEGIN IMMEDIATE`，在数据库层串行化活动预算检查与扣减、可用余额检查与提现受理、退款额度检查和关账检查。读请求使用普通事务。活动预算与提现都不依赖进程内锁，避免多进程/重启后失效。
- **索引**：为订单状态/时间、国家/状态、门店/时间、账本订单/主体/资金阶段、退款订单、争议商家、提现主体状态、银行回单状态、过户门店分别建立索引。金额计算不经过 SQLite REAL；JSON 仅保存十进制字符串。
- **故障注入与回滚**：`db.py::request_scope` 提供 `X-Fault-After-Writes` 与 `X-Fault-Inject`，`check_stage_fault` 分布在组织、订单、结算、退款、争议、提现、对账、退汇、关账、返点等关键写入点。任一点异常均由 `DatabaseManager.transaction` 回滚并关闭连接。
- **已知工程边界与局限**：银行回单自动凑单使用确定性动态规划子集和，规模极大时组合状态会增长；本基准数据规模下可控。`atomic=false` 当前仍采用整批事务，属于更严格但可能降低部分批次可用性的取舍。审计快照的 `as_of` 主要按 `recorded_at` 过滤，部分实体状态（如 withdrawal 当前状态）并非完整事件溯源重建。写接口默认信任 HQ 身份，没有额外实现面向终端用户的写权限 ACL。未连接真实银行、税务或外汇市场，所有外部资金流均为沙盒内确定性模型。

## 4. 五条可核验的核心实现声明

| 编号 | 核心声明 | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目五方守恒、多税率含税/价外处理、三方券尾差分摊与全额退款精确归零均由十进制金额核心统一保证。 | `money.py::allocate/qmoney/money`；`service.py::SettlementService._calculate`；`round2.py::Round2Mixin._reserve_coupons/_apply_refund` | `self_test.py` 校验完单/取消五方守恒；`self_test_round2.py::test_budget_and_full_refund` 校验含券订单全额退款后商家与总账归零。 |
| C2 | 三轮 SQLite Schema 均为幂等增量迁移，不删表，且 R1 老库可在 R3 代码下继续退款。 | `schema.py::DDL/ROUND2_DDL/ROUND3_DDL/ensure_columns/init_schema` | `self_test_round2.py::test_r1_migration_and_old_refund` 构造 R1 Schema 老库后启动 R3 并完成老单退款。 |
| C3 | 活动预算与账户提现通过数据库 `BEGIN IMMEDIATE` 串行化，高并发下不会超扣，穿仓欠款由账本净额推导。 | `db.py::DatabaseManager.transaction`；`round2.py::Round2Mixin._reserve_coupons`；`round3.py::Round3Mixin.request_withdrawal/_withdrawal_totals` | `self_test_round2.py::test_budget_and_full_refund` 两并发抢同一预算一成一败；`self_test_round3.py::test_withdrawal_concurrency_and_return` 两并发提现一成一败。 |
| C4 | 超额累进分段、月度回补、双模式过户、封账自动寻址与年度返点追溯重算均落到同一总账。 | `round2.py::Round2Mixin._progressive_commission/settle_brackets`；`round3.py::Round3Mixin.transfer_store/_resolve_period/recalculate_rebates` | `self_test_round2.py::test_bracket_trueup`；`self_test_round3.py::test_transfer_modes/test_closed_period_routing/test_rebate_idempotency_and_audit_auth`。 |
| C5 | 完单/取消、退款、银行回单均支持乱序暂存与后续自动汇合，关键写链路故障注入会完整回滚。 | `service.py::SettlementService._terminal_request/_merge_pending`；`round2.py::Round2Mixin._merge_pending_refunds`；`round3.py::Round3Mixin._try_match_unmatched`；`db.py::transaction/check_stage_fault` | `self_test.py` 校验乱序完单与订单写入回滚；`self_test_round3.py::test_out_of_order_statement_and_atomic_rollback` 校验水单先到、提现后自动核销及故障整批回滚。 |
