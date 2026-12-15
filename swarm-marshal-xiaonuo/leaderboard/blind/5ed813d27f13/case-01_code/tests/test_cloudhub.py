#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CloudHub 端到端回归测试套件（工位 qa_tester / 工单 #T4）。

覆盖：计费阶梯与高峰/SPOT 豁免、代金券全路径（回滚/退券）、作业状态机
（取消违约金 / reap 重置）、v1 老库幂等热迁移与审计篡改检测、安全鉴权与同库
多实例多线程并发压测。

执行纪律：每个测试使用独立临时目录与 daemon 服务线程，finally 中关闭服务；
不启动常驻前台服务、不遗留临时文件。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

# 基准时钟：2023-11-15 00:00:00 UTC（utc_hour = 0，非高峰）
MIDNIGHT = 1700006400
# 常见 UTC 小时边界点
H_0859 = MIDNIGHT + 8 * 3600 + 59 * 60   # 08:59 -> 非高峰
H_0900 = MIDNIGHT + 9 * 3600             # 09:00 -> 高峰
H_1000 = MIDNIGHT + 10 * 3600            # 10:00 -> 高峰
H_2059 = MIDNIGHT + 20 * 3600 + 59 * 60  # 20:59 -> 高峰
H_2100 = MIDNIGHT + 21 * 3600            # 21:00 -> 非高峰

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------------- #
# 通用 HTTP / 签名工具（对齐 smoke_public.py）
# --------------------------------------------------------------------------- #
def _sign(secret: str, method: str, path: str, ts: str, body: bytes) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    msg = f"{method.upper()}\n{path}\n{ts}\n{body_hash}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _req(base_url, method, path, payload=None, headers=None):
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        base_url + path,
        data=(body if method != "GET" else None),
        headers=hdrs,
        method=method,
    )
    try:
        with _OPENER.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"raw": raw}


def _boot(db_path, admin_token):
    from cloudhub.app import create_server

    srv = create_server(db_path=db_path, host="127.0.0.1", port=0, admin_token=admin_token)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    th = threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.02), daemon=True)
    th.start()
    return srv, base, th


def _stop(srv, th):
    try:
        srv.shutdown()
    except Exception:
        pass
    try:
        srv.server_close()
    except Exception:
        pass
    try:
        th.join(timeout=5)
    except Exception:
        pass


def _err_code(data):
    return (data.get("error") or {}).get("code")


# --------------------------------------------------------------------------- #
# 测试基类：独立临时库 + 单实例服务
# --------------------------------------------------------------------------- #
class _Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="cloudhub_t4_")
        self.db = os.path.join(self._td.name, "cloudhub.db")
        self.admin = "t4-admin-token"
        self.srv, self.base, self.th = _boot(self.db, self.admin)

    def tearDown(self):
        _stop(self.srv, self.th)
        self._td.cleanup()

    # ---- 请求封装 ----
    def admin_req(self, method, path, payload=None, base=None, token=None):
        return _req(base or self.base, method, path, payload, {"X-Admin-Token": token or self.admin})

    def tenant_req(self, tenant, secret, method, path, payload=None, now=MIDNIGHT,
                   ts=None, idem=None, sign_path=None, extra_headers=None,
                   include_now=True, base=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        pure = sign_path if sign_path is not None else path.split("?", 1)[0]
        if ts is None:
            ts = now
        headers = {
            "X-Tenant-Id": tenant,
            "X-Timestamp": str(ts),
            "X-Signature": _sign(secret, method, pure, str(ts), body),
        }
        if include_now and now is not None:
            headers["X-Now-Epoch"] = str(now)
        if idem:
            headers["Idempotency-Key"] = idem
        if extra_headers:
            headers.update(extra_headers)
        return _req(base or self.base, method, path, payload, headers)

    # ---- 业务快捷方法 ----
    def create_tenant(self, tenant, tier="STARTER", secret="sec", balance=0, now=MIDNIGHT):
        code, data = self.admin_req("POST", "/api/v1/admin/tenants", {
            "tenant_id": tenant, "name": tenant, "tier": tier,
            "api_secret": secret, "now_epoch": now,
        })
        self.assertEqual(code, 201, (code, data))
        if balance:
            c, d = self.topup(tenant, secret, balance, now=now)
            self.assertEqual(c, 200, (c, d))
        return data["data"]

    def topup(self, tenant, secret, amount, now=MIDNIGHT, idem=None, base=None):
        return self.tenant_req(tenant, secret, "POST", f"/api/v1/tenants/{tenant}/topup",
                               {"amount_cents": amount, "now_epoch": now}, now=now, idem=idem, base=base)

    def create_voucher(self, code, tenant, discount, min_spend, expires=None):
        if expires is None:
            expires = MIDNIGHT + 10 ** 6
        c, d = self.admin_req("POST", "/api/v1/admin/vouchers", {
            "code": code, "tenant_id": tenant, "discount_cents": discount,
            "min_spend_cents": min_spend, "expires_at_epoch": expires,
        })
        self.assertEqual(c, 201, (c, d))
        return d["data"]

    def submit(self, tenant, secret, job_id, gpu="A10", priority="NORMAL", est=100,
               submitted=MIDNIGHT, ttl=None, max_retries=None, voucher=None,
               now=None, idem=None):
        payload = {
            "job_id": job_id, "gpu_type": gpu, "priority": priority,
            "estimated_gpu_sec": est, "submitted_epoch": submitted,
        }
        if ttl is not None:
            payload["ttl_seconds"] = ttl
        if max_retries is not None:
            payload["max_retries"] = max_retries
        if voucher is not None:
            payload["voucher_code"] = voucher
        n = now if now is not None else submitted
        return self.tenant_req(tenant, secret, "POST", "/api/v1/jobs", payload, now=n, idem=idem)

    def get_job(self, tenant, secret, job_id, now=MIDNIGHT):
        return self.tenant_req(tenant, secret, "GET", f"/api/v1/jobs/{job_id}", now=now)

    def claim(self, worker="w1", now=MIDNIGHT, lease=60, base=None):
        return self.admin_req("POST", "/api/v1/workers/claim",
                              {"worker_node_id": worker, "now_epoch": now, "lease_seconds": lease},
                              base=base)

    def settle(self, tenant, secret, job_id, actual, now=MIDNIGHT, idem=None):
        return self.tenant_req(tenant, secret, "POST", f"/api/v1/jobs/{job_id}/settle",
                               {"actual_gpu_sec": actual, "now_epoch": now}, now=now, idem=idem)

    def fail(self, tenant, secret, job_id, now=MIDNIGHT, reason="boom"):
        return self.tenant_req(tenant, secret, "POST", f"/api/v1/jobs/{job_id}/fail",
                               {"reason": reason, "now_epoch": now}, now=now)

    def cancel(self, tenant, secret, job_id, now=MIDNIGHT):
        return self.tenant_req(tenant, secret, "POST", f"/api/v1/jobs/{job_id}/cancel",
                               {"now_epoch": now}, now=now)

    def reap(self, now):
        return self.admin_req("POST", "/api/v1/admin/reap", {"now_epoch": now})

    def statement(self, tenant, secret, now=MIDNIGHT):
        return self.tenant_req(tenant, secret, "GET", f"/api/v1/tenants/{tenant}/statement", now=now)

    def audit(self, base=None):
        return self.admin_req("GET", "/api/v1/admin/audit", base=base)


# --------------------------------------------------------------------------- #
# 1. 计费阶梯、等级折扣与高峰 / SPOT 豁免
# --------------------------------------------------------------------------- #
class TestPricing(_Base):
    def test_pricing_tiers_peak_and_spot(self):
        from cloudhub.billing import estimate_cost_cents, round_half_up

        # --- ENTERPRISE 3700s H100 NORMAL 非高峰 = 29376 分（8折 + 三段 600/3000/100）---
        # 有效秒数 = 600 + 3000*0.8 + 100*0.6 = 3060；3060*12 = 36720；*0.8 = 29376
        self.assertEqual(estimate_cost_cents("H100", 3700, "ENTERPRISE", "NORMAL", MIDNIGHT), 29376)
        # 端到端：提交作业的预留金额应与之一致
        self.create_tenant("t_price", tier="ENTERPRISE", secret="sp", balance=100000)
        c, d = self.submit("t_price", "sp", "j_price", gpu="H100", priority="NORMAL",
                           est=3700, submitted=MIDNIGHT)
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["pre_voucher_cents"], 29376)
        self.assertEqual(d["data"]["reserved_cents"], 29376)

        # --- UTC 边界：仅 [9,21) 加价 120% ---
        base_cost = estimate_cost_cents("A10", 600, "STARTER", "NORMAL", H_0859)  # 600*2 = 1200
        self.assertEqual(base_cost, 1200)
        self.assertEqual(estimate_cost_cents("A10", 600, "STARTER", "NORMAL", H_0859), 1200)  # 08:59 非高峰
        self.assertEqual(estimate_cost_cents("A10", 600, "STARTER", "NORMAL", H_0900), 1440)  # 09:00 高峰 1.2x
        self.assertEqual(estimate_cost_cents("A10", 600, "STARTER", "NORMAL", H_2059), 1440)  # 20:59 高峰
        self.assertEqual(estimate_cost_cents("A10", 600, "STARTER", "NORMAL", H_2100), 1200)  # 21:00 非高峰

        # --- SPOT 全时段免高峰加价：高峰 10:00 与凌晨 00:00 相同 ---
        spot_peak = estimate_cost_cents("H100", 1000, "STARTER", "SPOT", H_1000)
        spot_off = estimate_cost_cents("H100", 1000, "STARTER", "SPOT", MIDNIGHT)
        self.assertEqual(spot_peak, spot_off)

        # --- 半美分四舍五入（非银行家）：2.5 -> 3, 0.5 -> 1, 1/3 -> 0 ---
        self.assertEqual(round_half_up(Fraction(5, 2)), 3)
        self.assertEqual(round_half_up(Fraction(1, 2)), 1)
        self.assertEqual(round_half_up(Fraction(1, 3)), 0)
        self.assertEqual(round_half_up(Fraction(2, 3)), 1)
        # A10 1s HIGH STARTER 非高峰 = 2*1*1.25 = 2.5 -> 3（银行家舍入会得 2）
        self.assertEqual(estimate_cost_cents("A10", 1, "STARTER", "HIGH", MIDNIGHT), 3)


# --------------------------------------------------------------------------- #
# 2. 代金券全路径（回滚 / 退券 / 复用）
# --------------------------------------------------------------------------- #
class TestVoucher(_Base):
    def test_voucher_overrun_rollback_and_release(self):
        # ============ (a) settle 跌破 min_spend -> 折扣归 0 ============
        self.create_tenant("ta", tier="STARTER", secret="sa", balance=100000)
        self.create_voucher("V_MIN", "ta", discount=1000, min_spend=5000)
        c, d = self.submit("ta", "sa", "ja", gpu="A10", est=3000, submitted=MIDNIGHT, voucher="V_MIN")
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["pre_voucher_cents"], 5040)
        self.assertEqual(d["data"]["reserved_cents"], 4040)  # 5040-1000
        self.assertEqual(self.claim("wa", MIDNIGHT)[1]["data"]["job"]["job_id"], "ja")
        c, d = self.settle("ta", "sa", "ja", actual=1000, now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))
        # actual_pre = ref_eff(1000)*2 = 920*2 = 1840 < 5000 -> disc=0
        self.assertEqual(d["data"]["final_charge_cents"], 1840)
        self.assertEqual(d["data"]["refunded_cents"], 4040 - 1840)
        self.assertEqual(d["data"]["extra_charged_cents"], 0)
        # 券已被永久核销 -> 复用返回 409
        c2, d2 = self.submit("ta", "sa", "ja2", gpu="A10", est=100, submitted=MIDNIGHT, voucher="V_MIN")
        self.assertEqual(c2, 409, (c2, d2))
        self.assertEqual(_err_code(d2), "VOUCHER_ALREADY_USED")

        # ============ (b) 补差不足 402 无损回滚，充值后补结成功 ============
        self.create_tenant("tb", tier="STARTER", secret="sb", balance=50)
        self.create_voucher("V_OVR", "tb", discount=150, min_spend=0)
        c, d = self.submit("tb", "sb", "jb", gpu="A10", est=100, submitted=MIDNIGHT, voucher="V_OVR")
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["reserved_cents"], 50)  # 200-150
        self.assertEqual(self.claim("wb", MIDNIGHT)[1]["data"]["job"]["job_id"], "jb")
        # actual=1000 -> billable=120 -> pre=240, disc=150, final=90, extra=40 > balance(0)
        c, d = self.settle("tb", "sb", "jb", actual=1000, now=MIDNIGHT)
        self.assertEqual(c, 402, (c, d))
        self.assertEqual(_err_code(d), "INSUFFICIENT_BALANCE_FOR_OVERRUN")
        # 回滚：作业仍 RUNNING，冻结金与券原封不动
        st = self.statement("tb", "sb")[1]["data"]
        self.assertEqual(st["frozen_cents"], 50)
        self.assertEqual(st["balance_cents"], 0)
        self.assertEqual(self.get_job("tb", "sb", "jb")[1]["data"]["status"], "RUNNING")
        # 充值后补结成功，券核销
        self.assertEqual(self.topup("tb", "sb", 100, now=MIDNIGHT)[0], 200)
        c, d = self.settle("tb", "sb", "jb", actual=1000, now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))
        self.assertEqual(d["data"]["final_charge_cents"], 90)
        self.assertEqual(d["data"]["balance_cents"], 60)  # 100-40
        self.assertEqual(d["data"]["frozen_cents"], 0)
        c2, d2 = self.submit("tb", "sb", "jb2", gpu="A10", est=100, submitted=MIDNIGHT, voucher="V_OVR")
        self.assertEqual(c2, 409, (c2, d2))
        self.assertEqual(_err_code(d2), "VOUCHER_ALREADY_USED")

        # ============ (c) fail / cancel / reap 后券解绑可复用 ============
        self.create_tenant("tc", tier="STARTER", secret="sc", balance=100000)

        # fail (RUNNING)
        self.create_voucher("V_FAIL", "tc", 100, 0)
        self.assertEqual(self.submit("tc", "sc", "jc1", est=100, submitted=MIDNIGHT, voucher="V_FAIL")[0], 201)
        self.claim("wc", MIDNIGHT)
        self.assertEqual(self.fail("tc", "sc", "jc1", now=MIDNIGHT)[1]["data"]["status"], "FAILED")
        self.assertEqual(self.submit("tc", "sc", "jc1b", est=100, submitted=MIDNIGHT, voucher="V_FAIL")[0], 201)
        self.cancel("tc", "sc", "jc1b", now=MIDNIGHT)

        # cancel (QUEUED)
        self.create_voucher("V_CQ", "tc", 100, 0)
        self.assertEqual(self.submit("tc", "sc", "jc2", est=100, submitted=MIDNIGHT, voucher="V_CQ")[0], 201)
        cd = self.cancel("tc", "sc", "jc2", now=MIDNIGHT)
        self.assertEqual(cd[1]["data"]["status"], "CANCELLED")
        self.assertEqual(cd[1]["data"]["penalty_cents"], 0)
        self.assertEqual(self.submit("tc", "sc", "jc2b", est=100, submitted=MIDNIGHT, voucher="V_CQ")[0], 201)
        self.cancel("tc", "sc", "jc2b", now=MIDNIGHT)

        # cancel (RUNNING)
        self.create_voucher("V_CR", "tc", 100, 0)
        self.assertEqual(self.submit("tc", "sc", "jc3", est=100, submitted=MIDNIGHT, voucher="V_CR")[0], 201)
        self.claim("wc3", MIDNIGHT)
        rc = self.cancel("tc", "sc", "jc3", now=MIDNIGHT)
        self.assertEqual(rc[1]["data"]["status"], "CANCELLED")
        self.assertEqual(self.submit("tc", "sc", "jc3b", est=100, submitted=MIDNIGHT, voucher="V_CR")[0], 201)
        self.cancel("tc", "sc", "jc3b", now=MIDNIGHT)

        # reap 过期 QUEUED
        self.create_voucher("V_RP", "tc", 100, 0)
        self.assertEqual(self.submit("tc", "sc", "jc4", est=100, submitted=MIDNIGHT, ttl=10, voucher="V_RP")[0], 201)
        rp = self.reap(MIDNIGHT + 100)
        self.assertGreaterEqual(rp[1]["data"]["expired_count"], 1)
        self.assertEqual(self.get_job("tc", "sc", "jc4", now=MIDNIGHT + 100)[1]["data"]["status"], "EXPIRED")
        self.assertEqual(self.submit("tc", "sc", "jc4b", est=100, submitted=MIDNIGHT + 100, voucher="V_RP")[0], 201)

        # 券归属校验 403：用他租户的券
        self.create_tenant("td", tier="STARTER", secret="sd", balance=10000)
        self.create_voucher("V_OWN", "td", 100, 0)
        c, d = self.submit("tc", "sc", "jc_own", est=100, submitted=MIDNIGHT, voucher="V_OWN")
        self.assertEqual(c, 403, (c, d))
        self.assertEqual(_err_code(d), "TENANT_FORBIDDEN")

        # 券过期 400
        self.create_voucher("V_EXP", "tc", 100, 0, expires=MIDNIGHT + 10)
        c, d = self.submit("tc", "sc", "jc_exp", est=100, submitted=MIDNIGHT + 20, now=MIDNIGHT + 20, voucher="V_EXP")
        self.assertEqual(c, 400, (c, d))
        self.assertEqual(_err_code(d), "VOUCHER_EXPIRED")

        # 低于满减 400
        self.create_voucher("V_SPEND", "tc", 100, 100000)
        c, d = self.submit("tc", "sc", "jc_spend", est=100, submitted=MIDNIGHT, voucher="V_SPEND")
        self.assertEqual(c, 400, (c, d))
        self.assertEqual(_err_code(d), "VOUCHER_MIN_SPEND_NOT_MET")

        # 超额抵扣封顶（不倒找）：折扣远超券前价，最终实付 0
        self.create_voucher("V_CAP", "tc", 999999, 0)
        c, d = self.submit("tc", "sc", "jc_cap", est=100, submitted=MIDNIGHT, voucher="V_CAP")
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["reserved_cents"], 0)
        self.assertEqual(d["data"]["discount_cents"], 200)  # 封顶到券前价
        self.claim("wcap", MIDNIGHT)
        c, d = self.settle("tc", "sc", "jc_cap", actual=100, now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))
        self.assertEqual(d["data"]["final_charge_cents"], 0)
        self.assertEqual(d["data"]["refunded_cents"], 0)

        self.assertTrue(self.audit()[1]["data"]["all_balanced"])


# --------------------------------------------------------------------------- #
# 3. 作业状态机：取消违约金 + reap 重置
# --------------------------------------------------------------------------- #
class TestStateMachine(_Base):
    def test_cancel_penalty_and_reap_requeue(self):
        # ---- RUNNING 取消：10% half-up 违约金、不计 used_gpu_sec、计入审计 ----
        self.create_tenant("tc", tier="STARTER", secret="sc", balance=15)
        # L40 est=3s -> pre = 3*5 = 15 reserved
        c, d = self.submit("tc", "sc", "jc", gpu="L40", priority="NORMAL", est=3, submitted=MIDNIGHT)
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["reserved_cents"], 15)
        self.assertEqual(self.claim("wc", MIDNIGHT)[1]["data"]["job"]["job_id"], "jc")
        c, d = self.cancel("tc", "sc", "jc", now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))
        # penalty = round_half_up(15/10 = 1.5) = 2
        self.assertEqual(d["data"]["penalty_cents"], 2)
        self.assertEqual(d["data"]["refunded_cents"], 13)
        self.assertEqual(d["data"]["balance_cents"], 13)
        self.assertEqual(d["data"]["frozen_cents"], 0)
        st = self.statement("tc", "sc")[1]["data"]
        self.assertEqual(st["used_gpu_sec"], 0)             # 取消不增 used
        self.assertEqual(st["total_charged_cents"], 2)      # 仅违约金计入
        self.assertTrue(self.audit()[1]["data"]["all_balanced"])

        # ---- reap 超租约且可重试 -> 重置 QUEUED，保留冻结金 + ttl 顺延 ----
        self.create_tenant("tr", tier="STARTER", secret="sr", balance=1000)
        c, d = self.submit("tr", "sr", "jr", gpu="A10", priority="NORMAL", est=100,
                           submitted=MIDNIGHT, ttl=1000, max_retries=1)
        self.assertEqual(c, 201, (c, d))
        self.assertEqual(d["data"]["reserved_cents"], 200)  # frozen
        self.assertEqual(self.claim("wr", MIDNIGHT, lease=5)[1]["data"]["job"]["job_id"], "jr")
        rp = self.reap(MIDNIGHT + 10)  # lease_until = MIDNIGHT+5 < now
        self.assertGreaterEqual(rp[1]["data"]["requeued_count"], 1)
        j = self.get_job("tr", "sr", "jr", now=MIDNIGHT + 10)[1]["data"]
        self.assertEqual(j["status"], "QUEUED")
        self.assertEqual(j["retry_count"], 1)
        self.assertIsNone(j["worker_node_id"])
        # 冻结金保留
        st = self.statement("tr", "sr", now=MIDNIGHT + 10)[1]["data"]
        self.assertEqual(st["frozen_cents"], 200)
        self.assertEqual(st["balance_cents"], 800)
        # 重新可被抢，再放超租约 -> 重试耗尽 FAILED 退券解冻
        self.assertEqual(self.claim("wr2", MIDNIGHT + 10, lease=5)[1]["data"]["job"]["job_id"], "jr")
        rp = self.reap(MIDNIGHT + 2000)
        self.assertGreaterEqual(rp[1]["data"]["failed_count"], 1)
        self.assertEqual(self.get_job("tr", "sr", "jr", now=MIDNIGHT + 2000)[1]["data"]["status"], "FAILED")
        st = self.statement("tr", "sr", now=MIDNIGHT + 2000)[1]["data"]
        self.assertEqual(st["frozen_cents"], 0)
        self.assertEqual(st["balance_cents"], 1000)

        # ---- claim 排序 HIGH > NORMAL > SPOT, 再 submitted_epoch ASC, 再 job_id ASC ----
        self.create_tenant("to", tier="ENTERPRISE", secret="so", balance=1000000)
        self.submit("to", "so", "o_spot", priority="SPOT", est=10, submitted=MIDNIGHT + 5)
        self.submit("to", "so", "o_norm_b", priority="NORMAL", est=10, submitted=MIDNIGHT + 2)
        self.submit("to", "so", "o_norm_a", priority="NORMAL", est=10, submitted=MIDNIGHT + 2)
        self.submit("to", "so", "o_high", priority="HIGH", est=10, submitted=MIDNIGHT + 9)
        order = []
        for i in range(4):
            jb = self.claim(f"wo{i}", MIDNIGHT + 100, lease=600)[1]["data"]["job"]
            order.append(jb["job_id"])
        self.assertEqual(order, ["o_high", "o_norm_a", "o_norm_b", "o_spot"])

        # ---- 已过期 QUEUED 不可被抢 ----
        self.create_tenant("te", tier="STARTER", secret="se", balance=1000)
        self.submit("te", "se", "jexp", est=10, submitted=MIDNIGHT, ttl=10)
        self.assertIsNone(self.claim("we", MIDNIGHT + 100)[1]["data"]["job"])
        # 清理 jexp，避免下一段在 MIDNIGHT 抢单时误抢走 jexp（jexp < js 且当时未过期）
        self.reap(MIDNIGHT + 100)

        # ---- settle 上限 min(actual, floor(est*1.2)) 且 used_gpu_sec += actual ----
        self.create_tenant("ts", tier="STARTER", secret="ss", balance=1000)
        self.submit("ts", "ss", "js", gpu="A10", priority="NORMAL", est=100, submitted=MIDNIGHT)
        self.claim("ws", MIDNIGHT)
        c, d = self.settle("ts", "ss", "js", actual=200, now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))
        self.assertEqual(d["data"]["billable_gpu_sec"], 120)   # min(200, 120)
        self.assertEqual(d["data"]["final_charge_cents"], 240) # ref_eff(120)*2
        st = self.statement("ts", "ss")[1]["data"]
        self.assertEqual(st["used_gpu_sec"], 200)              # += actual

        self.assertTrue(self.audit()[1]["data"]["all_balanced"])


# --------------------------------------------------------------------------- #
# 4. v1 老库幂等热迁移 + 审计篡改检测
# --------------------------------------------------------------------------- #
class TestMigration(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="cloudhub_mig_")
        self.db = os.path.join(self._td.name, "old.db")
        self.admin = "mig-admin"

    def tearDown(self):
        self._td.cleanup()

    def _make_v1(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(
                """
                CREATE TABLE tenants (
                    tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL, tier TEXT NOT NULL,
                    balance_cents INTEGER NOT NULL DEFAULT 0, api_secret TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE ledger_entries (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL,
                    job_id TEXT, entry_type TEXT NOT NULL,
                    delta_available INTEGER NOT NULL DEFAULT 0,
                    balance_after INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE idempotency_cache (
                    idem_key TEXT PRIMARY KEY, req_hash TEXT, status_code INTEGER,
                    response_json TEXT, created_at INTEGER
                );
                """
            )
            # t1: 期初差额 500（balance 与历史流水不一致）
            conn.execute("INSERT INTO tenants VALUES (?,?,?,?,?,?)",
                         ("t1", "T1", "STARTER", 10500, "s1", MIDNIGHT))
            conn.execute(
                "INSERT INTO ledger_entries (tenant_id, job_id, entry_type, delta_available, balance_after, created_at)"
                " VALUES (?,?,?,?,?,?)", ("t1", None, "TOPUP", 10000, 10000, MIDNIGHT))
            # t2: ENTERPRISE 老租户，用于校验 quota 补齐
            conn.execute("INSERT INTO tenants VALUES (?,?,?,?,?,?)",
                         ("t2", "T2", "ENTERPRISE", 0, "s2", MIDNIGHT))
            conn.commit()
        finally:
            conn.close()

    def test_v1_migration_idempotent_and_tamper(self):
        self._make_v1()

        # 启动两次：均 all_balanced == True 且迁移幂等（baseline 仅一条）
        for _ in range(2):
            srv, base, th = _boot(self.db, self.admin)
            try:
                c, d = _req(base, "GET", "/api/v1/admin/audit", headers={"X-Admin-Token": self.admin})
                self.assertEqual(c, 200, (c, d))
                self.assertTrue(d["data"]["all_balanced"], d)
            finally:
                _stop(srv, th)

        # 校验补齐列：t2 quota 按等级补齐为 108000，t1 frozen/used 补 0
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT quota_gpu_sec, frozen_cents, used_gpu_sec FROM tenants WHERE tenant_id='t2'").fetchone()
            self.assertEqual(row[0], 108000)
            self.assertEqual(row[1], 0)
            self.assertEqual(row[2], 0)
            baseline = conn.execute(
                "SELECT COUNT(*) FROM ledger_entries WHERE entry_type='MIGRATION_BASELINE'").fetchone()[0]
            self.assertEqual(baseline, 1)  # 幂等，未重复插入
        finally:
            conn.close()

        # 人为篡改 t1 余额后重启：审计须真实检出 ledger_drift（all_balanced=False）
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE tenants SET balance_cents = balance_cents + 500 WHERE tenant_id='t1'")
            conn.commit()
        finally:
            conn.close()
        srv, base, th = _boot(self.db, self.admin)
        try:
            c, d = _req(base, "GET", "/api/v1/admin/audit", headers={"X-Admin-Token": self.admin})
            self.assertEqual(c, 200, (c, d))
            self.assertFalse(d["data"]["all_balanced"], d)
            self.assertTrue(len(d["data"].get("anomalies") or []) > 0, d)
        finally:
            _stop(srv, th)


# --------------------------------------------------------------------------- #
# 5. 安全鉴权 + 幂等 + 同库多实例多线程并发
# --------------------------------------------------------------------------- #
class TestAuthIdempotencyConcurrency(_Base):
    def test_auth_idempotency_and_concurrency(self):
        # ---------- 安全鉴权 ----------
        self.create_tenant("tsec", tier="STARTER", secret="ssec", balance=1000)

        # 缺失三头 -> 401 UNAUTHORIZED
        c, d = _req(self.base, "GET", "/api/v1/tenants/tsec/statement")
        self.assertEqual(c, 401, (c, d))
        self.assertEqual(_err_code(d), "UNAUTHORIZED")

        # X-Timestamp 非整数 -> 401 UNAUTHORIZED
        c, d = _req(self.base, "GET", "/api/v1/tenants/tsec/statement", headers={
            "X-Tenant-Id": "tsec", "X-Timestamp": "abc", "X-Signature": "x"})
        self.assertEqual(c, 401, (c, d))

        # 超 300s 签名窗口 -> 401 SIGNATURE_EXPIRED
        stmt_path = "/api/v1/tenants/tsec/statement"
        c, d = self.tenant_req("tsec", "ssec", "GET", stmt_path,
                               now=MIDNIGHT, ts=MIDNIGHT - 301)
        self.assertEqual(c, 401, (c, d))
        self.assertEqual(_err_code(d), "SIGNATURE_EXPIRED")

        # X-Now-Epoch 非法（非严格整数）-> 400 INVALID_ARGUMENT
        c, d = self.tenant_req("tsec", "ssec", "GET", stmt_path,
                               now=MIDNIGHT, extra_headers={"X-Now-Epoch": "12.5"})
        self.assertEqual(c, 400, (c, d))
        self.assertEqual(_err_code(d), "INVALID_ARGUMENT")

        # ?query 剥离签名：签名用纯路径，带 query 请求仍通过
        c, d = self.tenant_req("tsec", "ssec", "GET", stmt_path + "?dump=1&x=2",
                               sign_path=stmt_path, now=MIDNIGHT)
        self.assertEqual(c, 200, (c, d))

        # bool / float 非法类型 -> 400 INVALID_ARGUMENT
        c, d = self.tenant_req("tsec", "ssec", "POST", "/api/v1/tenants/tsec/topup",
                               {"amount_cents": True, "now_epoch": MIDNIGHT}, now=MIDNIGHT)
        self.assertEqual(c, 400, (c, d))
        self.assertEqual(_err_code(d), "INVALID_ARGUMENT")
        c, d = self.tenant_req("tsec", "ssec", "POST", "/api/v1/tenants/tsec/topup",
                               {"amount_cents": 1.5, "now_epoch": MIDNIGHT}, now=MIDNIGHT)
        self.assertEqual(c, 400, (c, d))
        self.assertEqual(_err_code(d), "INVALID_ARGUMENT")

        # 跨租户同 Idempotency-Key 隔离
        self.create_tenant("tx1", tier="STARTER", secret="sx1", balance=0)
        self.create_tenant("tx2", tier="STARTER", secret="sx2", balance=0)
        c1, _ = self.topup("tx1", "sx1", 100, idem="SHARED")
        c2, _ = self.topup("tx2", "sx2", 200, idem="SHARED")
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(self.statement("tx1", "sx1")[1]["data"]["balance_cents"], 100)
        self.assertEqual(self.statement("tx2", "sx2")[1]["data"]["balance_cents"], 200)

        # 同租户同 key 改载荷 -> 409 IDEMPOTENCY_CONFLICT
        self.assertEqual(self.topup("tx1", "sx1", 50, idem="K1")[0], 200)
        c, d = self.topup("tx1", "sx1", 999, idem="K1")
        self.assertEqual(c, 409, (c, d))
        self.assertEqual(_err_code(d), "IDEMPOTENCY_CONFLICT")

        # 402 失败不锁死幂等键：充值后同 key 重试成功
        self.create_tenant("tz", tier="STARTER", secret="sz", balance=0)
        c, d = self.submit("tz", "sz", "jz", gpu="A10", est=100, submitted=MIDNIGHT, idem="SUBK")
        self.assertEqual(c, 402, (c, d))
        self.assertEqual(_err_code(d), "INSUFFICIENT_BALANCE")
        self.assertEqual(self.topup("tz", "sz", 1000, now=MIDNIGHT)[0], 200)
        c, d = self.submit("tz", "sz", "jz", gpu="A10", est=100, submitted=MIDNIGHT, idem="SUBK")
        self.assertEqual(c, 201, (c, d))
        # 清理 jz，避免其残留在 QUEUED 被后续并发 claim 段一并抢走（9 != 8）
        self.assertEqual(self.cancel("tz", "sz", "jz", now=MIDNIGHT)[0], 200)

        # ---------- 同库双 create_server 实例 + 多线程并发 ----------
        srv2, base2, th2 = _boot(self.db, self.admin)
        try:
            # (A) 跨实例并发同幂等键充值，仅入账一次
            self.create_tenant("tpool", tier="ENTERPRISE", secret="spool", balance=0)
            bases = [self.base, base2]
            payload = {"amount_cents": 500, "now_epoch": MIDNIGHT}
            body = json.dumps(payload).encode("utf-8")
            ts = str(MIDNIGHT)

            def _topup_once(i):
                b = bases[i % 2]
                hdr = {
                    "X-Tenant-Id": "tpool", "X-Timestamp": ts,
                    "X-Signature": _sign("spool", "POST", "/api/v1/tenants/tpool/topup", ts, body),
                    "X-Now-Epoch": ts, "Idempotency-Key": "MPK",
                }
                return _req(b, "POST", "/api/v1/tenants/tpool/topup", payload, hdr)

            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(_topup_once, range(8)))
            self.assertTrue(all(code == 200 for code, _ in results), results)
            st = self.statement("tpool", "spool")[1]["data"]
            self.assertEqual(st["balance_cents"], 500)  # 并发只入账一次

            # (B) 多 worker 跨实例并发 claim 不双抢
            self.create_tenant("tclaim", tier="ENTERPRISE", secret="sclaim", balance=1000000)
            for i in range(8):
                self.assertEqual(self.submit("tclaim", "sclaim", f"jc{i}", gpu="A10",
                                             priority="SPOT", est=10, submitted=MIDNIGHT)[0], 201)

            def _claim(i):
                return self.claim(f"worker{i}", MIDNIGHT + 50, lease=600, base=bases[i % 2])

            with ThreadPoolExecutor(max_workers=16) as ex:
                cps = list(ex.map(_claim, range(16)))
            claimed = [cm[1]["data"]["job"]["job_id"] for cm in cps if cm[1]["data"]["job"]]
            self.assertEqual(len(claimed), 8)
            self.assertEqual(len(set(claimed)), 8)

            # (C) 并发抢余额：仅部分 submit 成功，绝不透支
            self.create_tenant("tbal", tier="ENTERPRISE", secret="sbal", balance=80)
            # A10 NORMAL 非高峰 est=10 -> reserved 20；100 仅容 5 单
            def _submit_bal(i):
                return self.submit("tbal", "sbal", f"jb{i}", gpu="A10", priority="NORMAL",
                                   est=10, submitted=MIDNIGHT)

            with ThreadPoolExecutor(max_workers=10) as ex:
                brs = list(ex.map(_submit_bal, range(10)))
            ok = [r for r in brs if r[0] == 201]
            insufficient = [r for r in brs if r[0] == 402 and _err_code(r[1]) == "INSUFFICIENT_BALANCE"]
            self.assertEqual(len(ok), 5, brs)
            self.assertEqual(len(insufficient), 5, brs)
            st = self.statement("tbal", "sbal")[1]["data"]
            self.assertEqual(st["balance_cents"], 0)
            self.assertEqual(st["frozen_cents"], 80)

            # (D) 并发抢配额：超出 quota 的提交被拒（409 QUOTA_EXCEEDED）
            self.create_tenant("tquota", tier="ENTERPRISE", secret="squota", balance=10 ** 9)
            # ENTERPRISE quota 108000；est=20000 -> 5 单 (100000) 可入，第 6 单 120000 超限
            def _submit_quota(i):
                return self.submit("tquota", "squota", f"jq{i}", gpu="A10", priority="SPOT",
                                   est=20000, submitted=MIDNIGHT)

            with ThreadPoolExecutor(max_workers=8) as ex:
                qrs = list(ex.map(_submit_quota, range(8)))
            qok = [r for r in qrs if r[0] == 201]
            qrej = [r for r in qrs if r[0] == 409 and _err_code(r[1]) == "QUOTA_EXCEEDED"]
            self.assertEqual(len(qok), 5, qrs)
            self.assertEqual(len(qrej), 3, qrs)

            # 最终平台审计必须完全对平
            self.assertTrue(self.audit(base2)[1]["data"]["all_balanced"])
        finally:
            _stop(srv2, th2)


if __name__ == "__main__":
    unittest.main()
