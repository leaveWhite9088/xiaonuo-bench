# -*- coding: utf-8 -*-
"""共享的故障注入断言：任意命名阶段、任意写入次数阈值的中途中止都必须完整回滚，成功后重放幂等。"""
from __future__ import annotations


def assert_rolls_back(test, note: str, send, observe, *, min_faults: int = 1, ok_status: int = 200,
                     max_writes: int = 200) -> None:
    """send(**fault) 发起写请求并返回 (status, body)；observe() 返回可观测状态（须可做相等比较）。"""
    before = observe()
    for stage in ("FAIL_MID_SETTLEMENT", "unheard-of-stage"):
        status, body = send(fault_stage=stage)
        test.assertEqual((status, body.get("error")), (500, "FAULT_INJECTED"), f"{note} / {stage}")
        test.assertEqual(observe(), before, f"{note}: {stage} 中止后状态被改动")
    faults = 0
    for limit in range(1, max_writes + 1):
        status, body = send(fault_after=limit)
        if status == 500:
            test.assertEqual(body["error"], "FAULT_INJECTED", note)
            test.assertEqual(observe(), before, f"{note}: 第 {limit} 次写入前中止后状态被改动")
            faults += 1
        else:
            test.assertEqual(status, ok_status, f"{note}: 阈值 {limit}: {body}")
            break
    else:
        test.fail(f"{note}: 写入次数超出预期")
    test.assertGreaterEqual(faults, min_faults, f"{note}: 中途故障次数不足")
    status, replay = send(fault_after=100_000)                                      # 成功之后重放必须幂等
    test.assertEqual((status, replay.get("duplicate")), (ok_status, True), f"{note}: 重放 {replay}")
