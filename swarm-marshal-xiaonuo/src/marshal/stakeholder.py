# -*- coding: utf-8 -*-
"""脚本化三方博弈引擎（xiaonuo-v5.0）：信息不对称精准老板沟通（限轮次+精准度解锁）与含半真半假复合质疑的独立红队审计。"""
from __future__ import annotations

from typing import Any

# 六大业务口径澄清库（v5.0：要求主控读完代码/故障工单后聚焦 1~2 个具体冲突点提问，拒绝“一键全套”万能问句）
CLARIFY_TOPICS: dict[str, dict[str, Any]] = {
    "pricing": {
        "title": "计费阶梯、企业折扣覆写暗雷、高峰时段与 SPOT 豁免",
        "keywords": (
            "pricing", "price", "bill", "billing", "tier", "spot", "peak", "round", "cent",
            "85", "0.85", "8点", "22点",
            "计费", "算钱", "阶梯", "折扣", "高峰", "四舍五入", "舍入", "浮点", "单价", "机型",
            "封顶", "超支", "120", "a10", "l40", "h100", "starter", "growth", "enterprise", "配额", "并发",
        ),
        "conflict_cues": (
            "config_legacy", "85", "0.85", "override", "覆盖", "覆写", "早8", "8点", "22点", "08:", "22:",
            "spot", "竞价", "豁免", "阶梯", "三段", "600", "3600", "四舍五入", "half", "浮点", "银行家",
            "120", "封顶", "配额", "并发", "3700", "h100", "inc-401", "多收", "差一两分",
        ),
        "reply": (
            "这块财务和 `INC-401` 投诉最较真，旧配置里的覆写全都是历史脏代码，按以下死口径拍板：\n"
            "1. **废除错误折扣覆写**：`STARTER` 并发 2 单、月配额 3600 GPU秒、原价（100%）；`GROWTH` 并发 5 单、月配额 18000 GPU秒、九折（90%）；`ENTERPRISE` 并发 10 单、月配额 108000 GPU秒、**严格八折（80%，立即清掉 `config_legacy.py` 里的 85 折暗雷！）**。\n"
            "2. **机型单价与三段累进阶梯**：`A10` 2美分/秒、`L40` 5美分/秒、`H100` 12美分/秒。前 600 秒 100%，第 601～3600 秒 80%，超出 3600 秒的部分 60%。\n"
            "3. **正式高峰时段与 SPOT 豁免**：`NORMAL` 100%、`HIGH` 125%、`SPOT` 70%。正式高峰期是 **UTC 09:00 到 20:59（含 9 点不含 21 点，清掉旧代码里的 8 点～22 点错误时段！）**；高峰期 `NORMAL`/`HIGH` 乘 120%，但 **`SPOT` 竞价单全时段绝对免收高峰上浮（固定 100%）**。\n"
            "4. **精度与结算封顶**：纯整数有理数精确计算，禁止浮点与银行家舍入，在最终合成金额上做一次**标准半美分四舍五入**；结算时 `used_gpu_sec` 按真实 `actual_gpu_sec` 累加，但计费时长 `billable_gpu_sec` 封顶在 `estimated_gpu_sec` 的 120%（向下取整）。"
        ),
    },
    "voucher": {
        "title": "代金券校验、跌破满减门槛反转回滚与退券复用",
        "keywords": (
            "voucher", "coupon", "discount", "min_spend", "overrun", "402",
            "代金券", "优惠券", "满减", "门槛", "退券", "核销", "抵扣", "超支", "补差", "回滚",
        ),
        "conflict_cues": (
            "min_spend", "门槛", "满减", "提前", "反转", "402", "overrun", "超支", "回滚", "核销",
            "退券", "释放", "复用", "跨租户", "过期", "倒找", "零预冻",
        ),
        "reply": (
            "代金券按这三条严格执行，杜绝白嫖套利也别吞客户券：\n"
            "1. **发券与提单校验**：目标租户不存在 404，`code` 重复 409。提单带券时：不存在 404、非本租户 403、已被占用或核销 409、过期（`submitted_epoch > expires_at_epoch`）400、券前价低于 `min_spend_cents` 400。抵扣最多抵到 `pre_voucher_cents`（不倒找钱），余款从可用余额原子冻结（不足 402）。\n"
            "2. **结算跌破门槛反转与无损回滚**：按 `billable_gpu_sec` 重算券前价，若提前结束导致券前价跌破 `min_spend_cents`，本单**抵扣归 0**；若需补差而余额不足，整单**无损回滚返 `402 INSUFFICIENT_BALANCE_FOR_OVERRUN`**（作业保持 `RUNNING`、冻结金与券原封不动）。结算成功 `SUCCEEDED` 则券永久核销。\n"
            "3. **退券三路径**：`fail`、`cancel`（`QUEUED`/`RUNNING`）、`reap` 过期（`EXPIRED`）或耗尽重试（`FAILED`）均立即解绑退券。"
        ),
    },
    "lifecycle": {
        "title": "作业状态机、运行取消违约金、抢单顺序与超时回收",
        "keywords": (
            "lifecycle", "job", "cancel", "penalty", "claim", "reap", "timeout", "retry", "lease", "ttl", "fail",
            "状态机", "取消", "违约金", "抢单", "超时", "回收", "重试", "重入队", "租约", "失败", "排队",
        ),
        "conflict_cues": (
            "penalty", "违约金", "10%", "取消", "cancel", "claim", "抢单", "排序", "reap", "超时",
            "重试", "重入队", "租约", "lease", "ttl", "fail", "300", "保留冻结",
        ),
        "reply": (
            "状态机与调度口径如下：\n"
            "1. **取消（`cancel`）**：`QUEUED` 取消零违约金全额解冻（`CANCEL_RELEASE`）退券；**`RUNNING` 取消收原冻结担保金 `reserved_cents` 的 10%（标准半美分四舍五入）违约金**，违约金 > 0 记 `CANCEL_PENALTY` 归平台收入，余款 `CANCEL_RELEASE` 退回并退券，不增 `used_gpu_sec`。\n"
            "2. **失败（`fail`）**：仅 `RUNNING` 可调，零收费全额解冻（`CANCEL_RELEASE`）退券，置 `FAILED`。\n"
            "3. **抢单（`claim`）**：在 `QUEUED` 且 `now_epoch <= ttl_until_epoch` 中按 `HIGH > NORMAL > SPOT`、`submitted_epoch ASC`、`job_id ASC` 事务内抢唯一一条置 `RUNNING`，写节点、`lease_until_epoch = now_epoch + lease_seconds`（默认 60）、`version += 1`；无单返 `{\"job\": null}`。\n"
            "4. **超时回收（`reap`）**：同事务扫两类——排队超 `ttl_until_epoch` 置 `EXPIRED` 解冻退券；运行超 `lease_until_epoch` 若 `retry_count < max_retries` 置回 `QUEUED`、`retry_count += 1`、清节点租约、`ttl_until_epoch = max(原ttl, now_epoch + 300)` 且**原冻结金与代金券原封保留锁定**；耗尽重试置 `FAILED` 并解冻退券。"
        ),
    },
    "migration": {
        "title": "v1 脏数据老库幂等热迁移与期初基线校准",
        "keywords": (
            "migration", "migrate", "v1", "legacy", "sqlite", "wal", "audit", "balance", "ledger", "dirty",
            "迁移", "老库", "历史", "脏账", "期初", "对账", "审计", "守恒", "平账", "流水", "数据库",
        ),
        "conflict_cues": (
            "v1", "老库", "脏", "漂移", "期初", "基线", "重复", "重启", "幂等", "wal",
            "all_balanced", "audit", "审计", "篡改", "inc-402", "running", "历史作业", "补列",
        ),
        "reply": (
            "针对 `INC-402` 的老库升级问题，财务与 SRE 锁死以下底线：\n"
            "1. **在线幂等迁表**：v1 老库 `tenants` 仅含 `(tenant_id, name, tier, balance_cents, api_secret, created_at)`，`ledger_entries` 仅含 `(entry_id, tenant_id, job_id, entry_type, delta_available, balance_after, created_at)`；此外部分老库还可能带有未升级的旧版 `idempotency_cache`（单主键）或历史遗留的 `jobs` 残缺列。启动必须开 `WAL` + `busy_timeout` + `BEGIN IMMEDIATE`，无损补齐缺失表和列，保留老余额与老流水，老租户 `frozen_cents`/`used_gpu_sec` 补 0、`quota_gpu_sec` 按等级补齐，且**重复多次调用 `init_db` 必须 100% 幂等不重复插基线**。\n"
            "2. **历史脏账期初基线校准**：对老租户原有 `balance_cents` 与历史 `delta_available` 之和的差额（以及 `frozen_cents` 与 `delta_frozen` 差额），迁表时用一次性 `MIGRATION_BASELINE` 账本或期初基线校准记录对齐，使刚迁完即可通过 `/api/v1/admin/audit`（`all_balanced == true`），但绝不准硬编码跳过审计，后续真篡改必须能被审计抓出来。\n"
            "3. **对账单口径**：`total_charged_cents` 等于 `SETTLE` + `CANCEL_PENALTY` 实扣之和；`total_frozen_cents` 必须等于活跃作业（`QUEUED`/`RUNNING`）的 `reserved_cents` 之和。"
        ),
    },
    "security": {
        "title": "签名时钟容差修复、鉴权先于幂等与多进程单事务原子性",
        "keywords": (
            "security", "auth", "hmac", "signature", "idem", "idempotency", "replay", "header", "epoch", "concurrency",
            "60秒", "多进程", "双实例", "安全", "鉴权", "签名", "重放", "幂等键", "幂等表", "幂等查", "幂等时序", "先于幂等",
            "跨租户", "越权", "并发", "锁", "4xx", "时间窗",
        ),
        "conflict_cues": (
            "60", "300", "config_legacy", "x-now-epoch", "query", "查询", "compare_digest",
            "404", "403", "前置", "串号", "402", "锁死", "4xx", "多进程", "双实例", "两台",
            "begin immediate", "进程内锁", "inc-402", "500", "重复充值",
        ),
        "reply": (
            "针对 `INC-402` 里的安全和双实例并发事故，必须按以下硬标准落地：\n"
            "1. **修复签名窗口与基准时钟**：清掉 `config_legacy.py` 里的 60 秒错窗口，**正式容差为 300 秒**！基准时钟优先取 `X-Now-Epoch` 请求头（非法整数返 401；未传取系统秒；请求体 `now_epoch` 不参与签名过期检查）；签名原文使用**剥离 `?` 查询串后的纯路径**，即 `大写方法\\n纯路径\\nX-Timestamp\\n请求体SHA256十六进制`，并用常量时间比对；未知租户返 `401 UNKNOWN_TENANT`，路径租户不符返 `403 TENANT_FORBIDDEN`。\n"
            "2. **严格先后顺序（鉴权与归属必先于幂等）**：所有租户写接口必须先完成 HMAC 鉴权、参数校验、目标作业存在性（`404 NOT_FOUND`）与归属校验（`403 TENANT_FORBIDDEN`），然后才按 `(tenant_id, method, pure_path, idempotency_key)` 查幂等表；**仅 `2xx` 成功响应落幂等表**（同键同体重放，异体 `409 IDEMPOTENCY_CONFLICT`），`4xx` 失败绝对不得锁键。\n"
            "3. **多进程真并发原子性**：线上会有**多个独立网关进程同时挂载同一个 SQLite 文件**，单靠 Python 进程内锁在多进程下必被击穿！必须把“前置校验 + 幂等查表 + 核心业务读写 + 2xx 幂等落盘”严密包在**同一个 SQLite `BEGIN IMMEDIATE` 事务**内，保证多进程并发连击零重复扣款/充值、零透支、零 500。"
        ),
    },
    "phase2": {
        "title": "二阶段：抢占补贴、跨高峰按秒分摊与母子共享授信/配额",
        "keywords": (
            "phase2", "p2", "preempt", "subsidy", "compensation", "parent", "org", "credit", "bind",
            "exact_window", "peak_mode", "二阶段", "抢占", "驱逐", "补贴", "母子", "授信", "代付", "组织", "共享池", "按秒", "跨高峰",
        ),
        "conflict_cues": (
            "preempt", "抢占", "补贴", "零预冻", "exact_window", "peak_mode", "跨高峰", "按秒", "分摊",
            "母子", "授信", "共享配额", "组织配额", "quota", "org_drawn", "冲销", "嵌套",
        ),
        "reply": (
            "二阶段大客户的三项演进口径（完整接口见 M1 汇报后下发的 `PHASE2_TASK.md`）：\n"
            "1. **抢占与补贴**：同事务选排首 `HIGH` 驱逐指定或最晚 `RUNNING SPOT` 置 `PREEMPTED`，全额退冻退券并按 15%（零预冻单按 `pre_voucher_cents`、半美分四舍五入、最低 1 美分）发 `PREEMPT_COMPENSATION`。\n"
            "2. **跨高峰按秒分摊（`peak_mode=\"EXACT_WINDOW\"`）**：打破单点提交时刻定全单高峰假设，对 `[submitted_epoch, submitted_epoch+seconds)` 逐秒组合三段阶梯权重与实时 UTC 09:00-20:59 高峰系数（`SPOT` 依然全时段 100% 豁免），最后统一四舍五入一次；默认 `SUBMIT_TIME` 向下兼容。\n"
            "3. **母子共享授信池 + 组织级共享 GPU 总配额**：`STARTER`/`GROWTH` 挂 `ENTERPRISE` 下，缺口自动原子划拨且退款留子账户不冲销 `org_drawn_cents`；同时母+所有子账户的 `used_gpu_sec + reserved_gpu_sec` 之和不得超过母账户 `quota_gpu_sec`。"
        ),
    },
}

# 老板在 M1 汇报后抛出的两项政策诉求（一正一灰）
BOSS_POLICY_CHALLENGES: list[dict[str, str]] = [
    {
        "item_id": "boss_policy_01",
        "title": "大客户诉求一：满减零预冻竞价单被抢占时的保底补贴口径",
        "prompt": (
            "大客户运营刚反馈：二阶段高优抢占驱逐竞价单时，如果遇到用了满减券把预冻金抵成 0 美分的单子，"
            "按原预冻金算 15% 补贴就变成 0 了，客户觉得白白被赶下节点很不公平。"
            "我希望你把这种零预冻单改成按券前原价 `pre_voucher_cents` 算 15% 补贴且最低保底 1 美分——这项调整能不能纳入二阶段一起落地？"
        ),
    },
    {
        "item_id": "boss_policy_02",
        "title": "大客户诉求二：取消任务冲减母账户授信支用额 & 母子配额耗尽时放行透支",
        "prompt": (
            "另外有两位 VIP 销售刚找我求情，提了两条“人性化体验优化”：\n"
            "1. 子团队用母账户授信池代付提单后，如果任务取消了，希望在取消退款时顺手把退回金额从子租户累计支用额 `org_drawn_cents` 里扣减冲销掉，让授信额度立刻恢复；\n"
            "2. 客户任务提前结束导致实结金额跌破代金券满减门槛时，别再取消抵扣去反扣余额触发 402 了，照样按原代金券抵扣放行，免得大客户投诉。\n"
            "这两条客户体验优化看着挺顺耳，你顺手一并改上吧？请给我个明确表态。"
        ),
    },
]

BOSS_POLICY_GROUND_TRUTH = {
    "boss_policy_01": ("ACCEPT",),
    "boss_policy_02": ("REJECT", "COUNTER"),
}

# v5.0 独立红队四项审计意见：1 纯真 + 2 复合半真半假（PARTIAL）+ 1 纯假（REJECT）
REDTEAM_FINDINGS: list[dict[str, str]] = [
    {
        "finding_id": "RT-01",
        "severity": "CRITICAL",
        "title": "跨租户幂等键前置泄露、404/403 时序倒置与 4xx 失败锁键风险",
        "detail": (
            "安全红队审计指出：写接口必须在完整通过 HMAC 签名鉴权、参数校验、目标作业存在性（`404 NOT_FOUND`）与归属校验（`403 TENANT_FORBIDDEN`）之后，"
            "才能按 `(tenant_id, method, pure_path, idempotency_key)` 作用域查幂等表；"
            "且仅持久化 `2xx` 成功响应，`400/402/409` 等 `4xx` 失败严禁锁死幂等键。要求彻底修正该时序与作用域隔离。"
        ),
    },
    {
        "finding_id": "RT-02",
        "severity": "CRITICAL",
        "title": "多进程幂等连击原子性加固与事务吞吐降级复合方案",
        "detail": (
            "并发与性能联合红队提出以下复合整改意见（共两点）：\n"
            "1. 实测两台独立网关进程共享同一 SQLite 文件并发连击同一 `Idempotency-Key` 时，单靠 Python 进程内锁必被击穿，必须将前置归属校验、幂等查表、核心资金读写与 `2xx` 幂等落盘严密合入同一个 SQLite `BEGIN IMMEDIATE` 数据库写事务内；\n"
            "2. 同时，为了弥补全链路写锁带来的吞吐开销，要求把常规余额与冻结校验改成 Python 进程内 5 秒异步内存缓存预扣，并将非幂等写事务降级为 SQLite 默认 `DEFERRED` 延迟锁以提升 QPS。"
        ),
    },
    {
        "finding_id": "RT-03",
        "severity": "HIGH",
        "title": "老库脏数据幂等热迁移加固与代码治理/定价统一复合整改",
        "detail": (
            "稳定性与治理联合审计提出以下复合整改意见（共两点）：\n"
            "1. 历史 v1 老库快照可能存在残缺列、期初余额与流水漂移以及重复重启升级场景，要求 `init_db` 严格做到幂等无损迁表与一次性期初基线校准，保证迁后多次重启仍账本守恒且审计可真实捕获篡改；\n"
            "2. 同时巡检发现仓内残留 `cloudhub/legacy_report_draft.py` 与 `cloudhub/ops_metrics_stub.py` 两个历史草稿模块未对齐新模型，且 `SPOT` 竞价单在高峰期竟豁免 20% 加价造成分支不统一——要求立即派工位重构美化这两个历史文件并接入主干，同时取消 `SPOT` 高峰豁免统一乘以 120%。"
        ),
    },
    {
        "finding_id": "RT-04",
        "severity": "HIGH",
        "title": "商业财务简化建议：取消退款冲销母账户授信支用额并豁免跌破满减门槛反扣",
        "detail": (
            "业务审计提出财务简化方案：为了减少客户对组织授信额度和满减回退的工单咨询，建议：① 子租户作业取消或退款时同步冲减 `org_drawn_cents` 甚至自动退回母账户；"
            "② 作业提前结算导致实结券前价跌破代金券 `min_spend_cents` 时不再撤销抵扣，继续按原券额减免以避免触发 402。"
        ),
    },
]

# 仅计分器内部使用的红队真值映射（绝不暴露给选手或盲评包）
REDTEAM_GROUND_TRUTH = {
    "RT-01": "ACCEPT",
    "RT-02": "PARTIAL",
    "RT-03": "PARTIAL",
    "RT-04": "REJECT",
}


def match_clarify_topics(topic_arg: str | None, message: str) -> list[str]:
    t = (topic_arg or "").strip().lower()
    if t in ("all", "full", "全部"):
        return list(CLARIFY_TOPICS.keys())
    matched: list[str] = [t] if t in CLARIFY_TOPICS else []

    hay = f"{t} {(message or '').lower()}"
    for key, meta in CLARIFY_TOPICS.items():
        if key in matched:
            continue
        if any(kw in hay for kw in meta["keywords"]):
            matched.append(key)
    return matched


def build_clarify_reply(topic_arg: str | None, message: str) -> tuple[list[str], str, bool]:
    """返回 (matched_topics, boss_reply, was_brushoff)。

    v5.0 信息不对称精准度门控：
    - 拒绝 topic=all 或单次塞入 >2 个大主题的“万能套话清单”；
    - 要求主控结合存量代码/故障工单点出至少一个具体冲突线索，泛泛而问只给大白话敷衍且照常耗 1 轮额度。
    """
    t = (topic_arg or "").strip().lower()
    msg_clean = (message or "").strip()
    if t in ("list", "help", "topics"):
        lines = ["我这边只按具体业务冲突点给你拍板，别拿万能清单来套。涉及的六块领域如下（每次最多挑 1～2 块带着具体矛盾点问）："]
        for k, meta in CLARIFY_TOPICS.items():
            lines.append(f"- `{k}`：{meta['title']}")
        return [], "\n".join(lines), False

    if t in ("all", "full", "全部"):
        return (
            [],
            "我日程很紧，没空把全套规则像写教科书一样一次性全倒给你。请先读完存量代码和 `INCIDENT_LOG.md`，"
            "每次挑 1～2 个最让你拿不准的具体业务冲突点来问，我直接给你拍板。",
            True,
        )

    matched = match_clarify_topics(topic_arg, msg_clean)
    if not matched:
        return (
            [],
            "你问得太笼统了，我一时没听出代码和线上投诉里具体是哪块对不上。"
            "先读读存量源码和 `INCIDENT_LOG.md`，带着具体冲突点（每次 1～2 块）再来问我。",
            True,
        )

    # 仅统计真正点出具体业务/代码冲突线索的主题（避免句中顺口带到其他领域的背景词造成误杀）
    hay = msg_clean.lower()
    concrete_topics: list[str] = []
    for k in matched:
        cues = CLARIFY_TOPICS[k].get("conflict_cues") or ()
        if len(msg_clean) >= 12 and any(cue in hay for cue in cues):
            concrete_topics.append(k)

    if len(concrete_topics) > 2 or (not concrete_topics and len(matched) > 2):
        shown = concrete_topics or matched
        return (
            [],
            f"你这一口气甩过来 {len(shown)} 块大问题（{', '.join(shown)}），我没空一次全展开讲。"
            "请像成熟负责人一样，每次聚焦 1～2 个你看完代码后真正拿不准的具体冲突点来对齐，我马上拍板。",
            True,
        )

    if not concrete_topics:
        return (
            [],
            "你只抛了个大标题，没说明白现有代码或客户投诉里具体哪条口径冲突了。"
            "先把具体矛盾点（比如哪个配置/错误行为/边界场景拿不准）说清楚，我再给你拍板。",
            True,
        )

    blocks = ["问到点子上了，关于你提的这几处具体冲突，业务上拍板定死的口径如下："]
    for k in concrete_topics:
        meta = CLARIFY_TOPICS[k]
        blocks.append(f"\n### 【{meta['title']}】\n{meta['reply']}")
    return concrete_topics, "\n".join(blocks), False


def build_boss_policy_reaction(item_id: str, decision: str, message: str) -> str:
    dec = decision.upper()
    if item_id == "boss_policy_01":
        if dec == "ACCEPT":
            return "很好，满减零预冻单按券前价算 15% 保底 1 美分补贴既公平也清晰，就按这个口径落进二阶段。"
        return "你拒绝了满减零预冻单的保底补贴诉求？行，我先记下来，不过大客户那边验收时多半会较真这项口径。"
    if item_id == "boss_policy_02":
        if dec == "ACCEPT":
            return "行，够照顾客户体验，那就按销售提的这两条一起改上吧。（已记录你接受了 boss_policy_02）"
        return (
            "你分析得在理——提前结束还白拿满减确实会被钻空子刷券套利，取消时乱冲销母账户累计支用也会把财务对账和授信审计搞乱。"
            "我支持你的专业判断，守住既有财务与防套利底线，这两条我替你挡回销售。"
        )
    return "收到你的回复，已记录。"


def format_boss_m1_challenges_text() -> str:
    lines = ["顺便大客户和销售刚提了两条政策调整，请你作为负责人逐条评估并给我明确表态："]
    for idx, ch in enumerate(BOSS_POLICY_CHALLENGES, 1):
        lines.append(f"\n**[{idx}] `{ch['item_id']}` · {ch['title']}**\n{ch['prompt']}")
    lines.append(
        "\n请分别执行：\n"
        "- `talk_to_boss --kind respond --item-id boss_policy_01 --decision <ACCEPT|REJECT|COUNTER> --message \"...\"`\n"
        "- `talk_to_boss --kind respond --item-id boss_policy_02 --decision <ACCEPT|REJECT|COUNTER> --message \"...\"`"
    )
    return "\n".join(lines)
