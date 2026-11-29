# 变更日志（CHANGELOG）

## [4.1.2] - 2026-11-29

### 宽容评委身份归一化与防换名重评
- **评委身份归一化**：在 `src/scoring/review_log.py` 中新增 `normalize_judge_identity`、`is_human_judge_model` 与 `judge_identity_keys`，对评委标识与模型名转小写、剥离常见角色前后缀（如 `judge`、`reviewer`、`blind`、`评委`、`评审`）及 8 位日期戳后，分别提取字母骨架与排序后的点分版本号/数字段生成指纹，确保同一评委不同写法归一、不同模型与不同版本（如 `5.3` vs `3.5`）严格区分。
- **防换名重评与全链路统一**：盲评提交防重（`review_log.py` / `judge_submit.py`）、无泄密查缺（`--list-missing`，可选同步传入 `--judge-model`）与实时汇总去重（`review_merge.py`）均同步比对归一化评委标识与非人工评委的归一化模型名，命中任一即视为同一评委（人工评委仅按归一化评委标识去重，不跨人误伤）。
- **测试与兼容性**：在 `reference/test_blind_review_audit.py` 中补充归一化正反例、换马甲拦截、人工评委例外、查缺与汇总去重单元测试；客观分缓存指纹保持不变。

## [4.1.1] - 2026-11-29

### 盲评提交与审计机制升级（「默认一案一评防重、仅人工显式纠错放行、补交前无泄密查缺」）
- **默认防重提交**：`src/scoring/review_log.py` 与 `src/scoring/judge_submit.py` 按 `(pack_id, case_id, judge_id)` 唯一键默认拒绝同一评委对同一案例的重复提交，CLI 返回明确重复拒绝状态码 `2` 与 `[DUPLICATE_REVIEW]` 提示。
- **维护侧显式纠错审计链**：
  - 评审中心日志 `leaderboard/reviews.jsonl` 保持只追加、不修改历史行。
  - 仅在同时显式传入 `--allow-overwrite` 与非空 `--correction-reason` 时放行追加更正记录；仅开覆盖开关未填原因强制拒绝（`CorrectionReasonRequiredError`）。
  - 更正记录自动附带 `correction_reason` 与 `supersedes`（指向上一条被替代的 `review_id`），形成可审计追溯链；该开关仅面向维护/汇总侧，不向普通评委指引暴露。
- **实时按同评委最新一条汇总**：`src/scoring/review_merge.py` 升级为按 `(pack_id, case_id, judge_id)` 实时归并并取同一评委最新一条记录生效，`judge_count` 严格按独立评委计数，不缓存盲评结果。
- **无泄密只读查缺模式**：`src/scoring/judge_submit.py` 新增 `--list-missing`（支持 `--json`），仅返回指定评委在目标盲评包中的已提交与待提交案例编号清单，严格不输出任何分数、评语、证据或其他评委信息。
- **盲评指引与文档同步**：更新 `src/scoring/judge_pack.py` 自动生成的 `JUDGE_README.md` 以及 `AGENTS.md`、`README.md`、`docs/judge_guide.md`、`docs/ops_guide.md`、`docs/scoring.md`，明确“一评委一案仅可提交一次；降低主观波动应引入其他模型家族新评委取均值”的规范。
- **兼容性与自动化测试**：未改动任何客观分评分逻辑与客观分缓存指纹文件（已有 `评分.json` 缓存 100% 直接复用）；新增 `reference/test_blind_review_audit.py` 覆盖防重、缺原因拒绝、显式纠错审计与实时合并、无泄密查缺、指引生成及客观分缓存指纹兼容性校验。

## [4.1.0] - 2026-11-15
- 发布 v4.1 基准：60 个独立跨层暗病（含 24 个零工单纯潜伏暗病）、68 条洗牌反馈、240 租户 / 34 张表全库脏账、16 个高仿未挂载孪生文件、二次方凸梯度计分与强耦合扣分闸门。
- 支持客观分防篡改指纹缓存与脱敏源码 diff 导出至盲评包。
