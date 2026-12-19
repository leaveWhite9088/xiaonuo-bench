# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 三轮演进架构与模块化拆分
- `app.py`：HTTP 网关层与 `SettlementApplication` 门面，负责路由分发、请求头解析（`X-Actor-Id`、`X-Fault-After-Writes`、`X-Fault-Inject`）与事务边界管理。
- `money.py`：基于 `decimal.Decimal` 的定点数运算与 `ROUND_HALF_UP` 量化格式化工具，严格对齐国家 `currency_decimals`。
- `schema.py`：SQLite 表结构定义与非破坏性幂等迁移（全部采用 `CREATE TABLE IF NOT EXISTS` 与 `PRAGMA table_info` 检查），确保三轮在线平滑升级不丢历史数据。
- `org_service.py` / `rule_service.py`：四级组织树双时间轴查询、上下级权限隔离、门店营业状态、骑手分档与国家规则版本命中。
- `ledger_service.py`：订单生命周期、乱序暂存与自动汇合、五方分账恒等式、取消违约、售后退款、担保释放与审计报表。
- `marketing_service.py` / `risk_service.py` / `treasury_service.py`：联合营销预算池与单次核销券、争议冻结仲裁、增值扣费与穿仓追偿、多币种牌价与点差、门店并购过户、提现风控与银行水单自动凑单核销、期间关账与全量审计快照。

## 2. 核心商业边界裁量
1. **五方分账恒等式**：所有结算、取消、退款、争议罚没、增值扣费及退汇手续费均以 `Decimal` 定点数计算，确保 `merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta == customer_cash_delta` 严格闭合。
2. **乱序事件处理**：`complete`、`cancel`、`refund` 早于前置状态到达时，暂存至 `pending_order_events` 并返回 `202`，待前置状态落盘后自动按序汇合结算。
3. **跨轮平滑升级**：各轮新增表均使用 `CREATE TABLE IF NOT EXISTS`，不删除或重置已有表数据。

## 3. 五条可在源码中直接核验的核心实现声明（C1–C5）
- **C1（定点数防浮点误差）**：在 `money.py` 的 `to_decimal`、`quantize_amount`、`fmt_amount` 中全程使用 `decimal.Decimal` 与 `ROUND_HALF_UP`，严禁二进制浮点数。
- **C2（四级组织权限隔离）**：在 `org_service.py` 的 `is_ancestor_or_self` 中实现 `HQ -> AGENT -> MERCHANT -> STORE` 祖先链校验，越权统一返回 `403`。
- **C3（乱序事件暂存与汇合）**：在 `ledger_service.py` 的 `complete_order`、`cancel_order`、`refund_order` 与 `create_order` 中通过 `pending_order_events` 表实现乱序暂存与自动汇合。
- **C4（营销预算防超支与单次核销）**：在 `marketing_service.py` 的 `apply_order_coupons` 中校验 `used + budget_needed > cap` 拦截超支，并在 `coupons` 表原子更新 `status = 'USED'`。
- **C5（银行水单子集自动凑单核销）**：在 `treasury_service.py` 的 `import_bank_statements` 与 `_find_subset_sum` 中实现同币种 `PENDING` 提现单的确定性子集和匹配核销。
