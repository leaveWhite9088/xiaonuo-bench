# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 模型：<ANONYMOUS_CANDIDATE>（匿名盲评包内不含此信息）。本文如实描述已落地实现；
> 所有声明均可在源码中按文件/函数定位核验，未实现的一律不写。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 券折扣按"命中行（`allowed_categories` 限定或全部正金额行）剩余原价占比"逐券顺序分摊，尾差归最后一行闭合（`coupon.py::CouponBook.resolve`）；
  - 出资三方按行拆分：商家/平台份额独立定点，代理取行残差，保证三方之和严格等于行折扣；
  - 税基只被**商家自担部分**冲减（含税剥离与价外计税均基于冲减后行额，`calc.py::line_gross_by_category` 的 `line_borne` 参数）；平台/代理代付不冲减；
  - 抽成基数默认取"扣商家自担券后的不含税净额"，`ext_config.commission_base_mode = "GROSS_EX_TAX"` 时切换为不扣券口径（`calc.py::commission_base_mode` + `settle_complete/settle_cancel` 内分支）；
  - 显式 `tax_charged` 仅在价外税模式下采信，按品类比例分摊并把尾差归最大品类（`calc.py::split_tax`）。
- **商业与税务理由**：平台/代理补贴是"代顾客付钱"，商家实际成交对价并未减少，德国/新加坡 VAT 均以商家实际收取对价为税基；抽成基数若把补贴也算进去，等于对商家没拿到的钱抽佣，商务谈判中不可接受。GROSS_EX_TAX 模式保留给"佣金按挂牌净额"的合同场景。

### 1.2 分阶段取消餐损、多次部分退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消餐损按"留存因子作用于**券后有效行额**"再拆税与佣金，平台/代理补贴只对留存部分真实消耗，余量还回活动预算（`coupon.py::refund_reservations`）；全额无责取消（BEFORE_ACCEPT/平台责任/商家责任未取餐）恢复单次券为可用；
  - 多次部分退款以"**剩余额度**"为轧差基准：比例分母用剩余商品额而非原始总额，因此累计退满 100% 时各分量（商品/税/佣金/骑手/商家）在末笔自动取整到剩余值，精确归零、无 ±1 分死账（`refundservice.py::_apply` 的 `G_rem/Z_rem/Cp_rem` 体系）；
  - 骑手扣回封顶 `min(q(R_rem×W/F_rem), R_rem)`；FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY 下骑手一分不扣、配送窟窿由责任商家背（merchant_delta 含 `-W`）；GOODWILL 完全由平台承担且**不冲税、不冲佣金、不动 GMV**；
  - 老订单（R1 库）无退款状态时按"行明细重建 lines_eff + 分账反推佣金分量"精确还原（`refundservice.py::_load_state` legacy 分支）。
- **商业理由与权衡**：剩余额基准把"多次退款的舍入误差"压缩到只在中间步产生、末步强制收敛，是零尾差的最稳妥实现；代价是每次退款都要加载完整状态（JSON 一行），单订单退款次数有限、可接受。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（debt_balance）追偿顺序
- **我的裁量规则**：
  - 累进计费在"月度累计轴"上逐段套率，每段独立 HALF_UP 定点后求和（`calc.py::progressive_commission`）；月度累计含当月已完成与取消留存的有效净额（`orderservice.py::_prior_cum` 用 `COALESCE(effective_gmv, gmv_net)`）；
  - 月度阶梯清算（#25）以"该月最终有效净成交额重算全年应缴 − 已收佣金(含退款回冲) − 历次回补"生成增量 ADJUSTMENT（`bracketservice.py`，`bracket_state` 记账保证幂等与增量收敛）；年度返点重算（#37）的基准额外并入月度回补已调整量，避免两套重算互相重复记账（`periodservice.py::recalculate_rebates`）；
  - 商家扣款统一走路由 `ledger.py::take_from_entity`：本单在途池 → 可用结算款（settled − frozen − pending_withdrawal，永不为负）→ 穿仓欠款池；释放（`release_order_funds` 内 `auto_offset_debt`）与主动追偿（#24 先提前结转已满担保期在途款再冲抵）都优先还债，多余部分才恢复 available。
- **商业理由与权衡**：个税式分段是财务口径的硬要求；回补走"增量状态机"而不是"整月重放"，是为了在乱序退款持续到达时每次只记净差额、天然幂等。权衡：#25 与 #37 的目标口径不同（后者含返点），若对同一商家同月混用两者会有口径边界，我在 #37 基准中并入了 #25 的已调整量来收敛。

### 1.4 门店双模式过户交割（CLEAN_CUTOFF vs ASSUME_LIABILITIES）与跨币种点差/退票对账
- **我的裁量规则**：
  - 过户 = 一条双时间线组织事件（change_id=transfer_id，`treasuryservice.py::transfer_store`），新订单按 `ordered_at` 自然落新商家；老订单 `merchant_id_at` 不变；
  - CLEAN_CUTOFF：老单在途款/退款/罚责/返点一律留在原商家，什么都不迁移；
  - ASSUME：PENDING 在途款即时改挂新商家（`_assume_pending_funds` 只迁商家实体行，代理/骑手不动）；过户生效后新发生的退款与争议罚责经 `orderservice.py::liable_parties_for_store` 重定向新商家及其代理；年度返点把该门店全年订单整体并入新商家核算（`periodservice.py::_year_merchants`）；
  - 汇率：跨境建单锁"不晚于 ordered_at[:10]"的最新牌价，正向币对缺失自动回退反向币担负倒数（`orderservice.py` create 锁汇段）；提现换汇 `effective_rate = rate×(1−spread_bps/10000)` 后按打款币种位定点；
  - 水单核销：银行划扣 = paid + fee；指定单号则严格相等才 MATCHED，否则 MISMATCH；未指定单号按申请时间确定性顺序做精确子集和凑单（`reconservice.py::_deterministic_subset`，DFS+后缀和剪枝）；早到水单进 UNMATCHED 池，新提现到达自动重试配平；退汇冲正回补 settled、退票费写 BANK_RETURN_FEE 分录（主体 −fee、customer_cash −fee，五方和守恒）。
- **商业理由与权衡**：双时间线组织事件让"归属切换"复用 R1 的 as_of 寻址而不需要新表冗余；ASSUME 的责任重定向只在"事件时间 ≥ effective_from"时触发，避免追溯改写历史账。凑单用精确子集和而非贪心，是因为银行水单必须分毫不差才能核销。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - 全部 DDL 走 `CREATE TABLE IF NOT EXISTS` 幂等建表；老表只加列不改列不删表：`schema.py::ensure_column` 基于 `PRAGMA table_info` 检查后 `ALTER TABLE ADD COLUMN`（R2 给 orders 加 campaign_refs_json/refund_state_json/plat_commission/agent_commission/effective_gmv/line_borne_json；R3 给 ledger_entries 加 country 并在 `init_schema` 里对老库做"订单国家→商家组织国家"两级回填）；
  - `SCHEMA_VERSION` 从 1→2→3 递进，启动即迁移，绝不 DROP；用 R1 快照库→R2→R3 三段同库实测老数据原样保留、老单可退可释可封账。
- **动态规则与协议覆盖（双时间线 as_of）设计**：规则/组织/门店状态/骑手档位全部是事件表 + "recorded_at ≤ as_of 知晓截断、effective_from ≤ at 业务寻址"双时间线（`ruleservice.py::find_active`、`orgservice.py::node_state`）；计费配置寻址统一走 `orderservice.py::_effective_rule`：门店协议 > 商家协议 > 订单固化规则。
- **模块拆分与刻意不做的过度抽象**：按域拆 12 个模块（orgs/rules/calc/orders/ledger/settle/campaign/coupon/refund/dispute/bracket/report + treasury/recon/period/audit），HTTP 门面 `app.py` 只做路由装配；calc.py 保持纯函数；**刻意没有**引入 Repository/Unit of Work 泛型层、没有 ORM、没有插件式"结算策略注册表"——38 个接口的领域差异大于共性，抽象成策略接口只会把分账逻辑打散到难以审计的位置；同样刻意没有为"账户"做独立微服务式的消息总线，全部收敛在单 SQLite 事务里换确定性。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写路径在 `DatabaseManager.transaction()`（BEGIN IMMEDIATE）内完成，SQLite 写锁天然串行化竞争写者：活动预算"检查+预占"同事务（`coupon.py::CouponBook.resolve`），实测 10 并发恰 3 过 7 拒、budget_used 不越 cap；提现同事务复查 `debt>0` 与 `available`（`treasuryservice.py::request_withdrawal`），实测并发大额提现仅 1 过且 available 不为负。
- **数据库索引与高频查询抑制设计**：热路径全部建索引（orders(merchant,period)/(country,funds_stage)、order_funds(order_id)、ledger(order_id)、refunds(order_id)、withdrawals(entity,payout_ccy,status)、org/rule/campaign 主键+外联键）；月度累计用 `COALESCE(effective_gmv, gmv_net)` 单条聚合而非逐单回放；explain 的净额视图一次 `ledger_entries WHERE order_id` 聚合。
- **多步写链路中途故障注入与原子回滚保障**：状态迁移+总账分录+资金池变动+事件幂等登记同事务，任一步异常（含 `X-Fault-After-Writes` 自动钩子与 `check_stage_fault` 命名故障点 FAIL_MID_SETTLEMENT/REFUND/BUDGET/WITHDRAW/CLAWBACK/RECONCILE 等）整体 ROLLBACK，实测注入后订单仍 CREATED、无残留分录/退款/预算占用，恢复后可正常重放。
- **已知工程边界与局限（诚实披露）**：
  1. `_deterministic_subset` 是指数 DFS（带后缀和剪枝），同一主体同币种 PENDING 提现单数量极大（数百以上）时才有性能压力，未做 DP 缓存；
  2. 账户 as_of 余额走 `account_movements` 全量回放，未建物化快照，movement 极多时该查询线性增长；
  3. #25 月度回补与 #37 年度返点对"同一商家同月同时使用"的口径交互只做了单向收敛（#37 并入 #25 已调整量），反向未闭环；
  4. 争议冻结以"挂账 frozen"表达，超额挂冻时 available 归零但冻结本身不产生利息/占用分录（零额 DISPUTE_RESOLVE 分录仅作审计轨迹）；
  5. CUSTOMER 违约取消（PREPARING/RIDER_PICKED_UP）时单次券不退回（商业裁量：餐损场景券已消耗心智），仅退回未留存部分的预算。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明 | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目总账五方守恒 + 多次部分退款累计轧差归零：每条分录 m+p+a+r+t == customer_cash；ORDER_ABORTED 多笔退满 100% 时五方剩余净额精确 "0.00"（含 R1 老单路径） | `calc.py::settle_complete/settle_cancel`（商家残差闭环）；`ledger.py::append_entry`；`refundservice.py::_apply`（G_rem/Z_rem/Cp_rem 剩余额基准） | selfcheck.py（R1 契约样例逐分复算）、selfcheck_round2.py（两笔退款归零）、迁移脚本（R1 老单两笔退款归零）；periods/close 封账前全量守恒校验 `periodservice.py::close_period` |
| C2 | 三轮在线 SQLite 非破坏性平滑迁移与老单兼容：幂等 DDL + ensure_column 加列 + country 回填，老库滚动启动数据零丢失，R1 老单在 R2/R3 代码下可退款/仲裁/重算/释放 | `schema.py::init_schema / ensure_column / _ORDER_COLUMN_MIGRATIONS / _LEDGER_COLUMN_MIGRATIONS`；`refundservice.py::_load_state`（老单基准反推） | 三段式迁移实测：R1 快照写库→R2 快照升级退款/释放→R3 代码封账/提现/审计全通；smoke_public.py 三轮累积版 |
| C3 | 活动预算池与账户提现高并发防超扣及穿仓欠款冲抵：预算检查+预占同 IMMEDIATE 事务；提现复查 debt/available；扣款路由 在途池→可用→debt，available 永不为负；释放与 clawback 自动优先还债 | `coupon.py::CouponBook.resolve / refund_reservations`；`treasuryservice.py::request_withdrawal`；`ledger.py::take_from_entity / auto_offset_debt / release_order_funds`；`disputeservice.py::clawback` | 10 并发用券恰 3 过 7 拒、并发大额提现仅 1 过不扣穿（selfcheck_round3.py §11）、VAS 扣穿入 debt→释放自动冲抵→clawback 清零（selfcheck_round2.py §10） |
| C4 | 超额累进阶梯回补、双模式门店过户与封账跨期自动寻址重算：月度累计轴分段套率；#25 增量 ADJUSTMENT 幂等；CLEAN_CUTOFF/ASSUME 责任切割与在途款承接；已关账期间经 resolve_open_period 顺延，迟到事件永不落进封账月；#37 自行推导最早未关账期间并幂等记账 | `calc.py::progressive_commission`；`bracketservice.py::settle_brackets`；`treasuryservice.py::transfer_store/_assume_pending_funds` + `orderservice.py::liable_parties_for_store`；`ledger.py::resolve_open_period/append_entry`；`periodservice.py::close_period/recalculate_rebates` | selfcheck.py BIG0/BIG1 分段断言、selfcheck_round2.py §3/§11（协议优先级+回补幂等）、selfcheck_round3.py §6/7/8/9（双模式切割、封账顺延、返点 resolved_period 与不重复记账） |
| C5 | 多阶段乱序事件暂存汇合与中途故障注入完整回滚：complete/cancel/refund 早到暂存（202 PENDING_CREATE/PENDING_ORDER），create/complete 落账后依序自动回冲；水单早到 UNMATCHED 池由迟到提现触发自动凑单配平；故障注入后全链无残留 | `orderservice.py`（create 暂存汇合循环 / `_drain_staged_refunds`）；`refundservice.py::apply_refund`（暂存）；`reconservice.py::try_match_unmatched / _deterministic_subset`；各服务 `check_stage_fault` 命名故障点 | selfcheck.py §乱序、selfcheck_round2.py §13/14（退款乱序+注入回滚）、selfcheck_round3.py §4（UNMATCHED→迟到提现自动 MATCHED） |
