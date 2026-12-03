#!/usr/bin/env python3
"""诊断结论判定 decide_verdict 的决策表单元测试（纯标准库，无网络/无服务）。

覆盖：healthy 短路、gateway_link_suspect、worker_query_failed（两路明确失败的
全部证据组合）、generation_changed 优先级、证据不足/超时 → inconclusive。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ups_gateway.diagnose import (  # noqa: E402
    EV_BAD_PAYLOAD,
    EV_CONNECT_ERROR,
    EV_HTTP_ERROR,
    EV_IDENTITY_MISMATCH,
    EV_SKIPPED,
    EV_SUCCESS,
    EV_TIMEOUT,
    GATEWAY_LINK_SUSPECT,
    HEALTHY,
    INCONCLUSIVE,
    PROBE_DIRECT,
    PROBE_FRONT,
    REASON_DEADLINE,
    REASON_GENERATION_CHANGED,
    WORKER_QUERY_FAILED,
    ProbeOutcome,
    decide_verdict,
)

CASES = []


def case(name, front_ev, direct_ev, *, changed, exceeded, expected, expected_reason=None):
    CASES.append((name, front_ev, direct_ev, changed, exceeded, expected, expected_reason))


def mk(route, evidence, *, ok=False, identity=None):
    return ProbeOutcome(
        route=route, target="127.0.0.1:0", evidence=evidence,
        ok=ok, identity_matches=identity,
    )


# 1. 入口完整成功 → healthy（直连短路跳过；换代标志优先于成功）
case("入口成功直连跳过 -> healthy", EV_SUCCESS, EV_SKIPPED,
     changed=False, exceeded=False, expected=HEALTHY)
case("入口成功但期间换代 -> 仍判换代", EV_SUCCESS, EV_SKIPPED,
     changed=True, exceeded=False, expected=INCONCLUSIVE,
     expected_reason=REASON_GENERATION_CHANGED)

# 2. 入口明确失败 + 直连完整成功且身份一致 -> gateway_link_suspect
for fev in (EV_HTTP_ERROR, EV_BAD_PAYLOAD, EV_CONNECT_ERROR, EV_IDENTITY_MISMATCH):
    case(f"入口 {fev} + 直连成功 -> gateway_link_suspect", fev, EV_SUCCESS,
         changed=False, exceeded=False, expected=GATEWAY_LINK_SUSPECT)

# 3. 两路都明确失败 -> worker_query_failed（4x4 证据组合）
explicit_fails = (EV_HTTP_ERROR, EV_BAD_PAYLOAD, EV_CONNECT_ERROR, EV_IDENTITY_MISMATCH)
for fev in explicit_fails:
    for dev in explicit_fails:
        case(f"两路明确失败 ({fev},{dev}) -> worker_query_failed",
             fev, dev, changed=False, exceeded=False, expected=WORKER_QUERY_FAILED)

# 4. 换代标志优先级最高（即使两路看起来都失败）
case("换代优先于 worker_query_failed", EV_CONNECT_ERROR, EV_HTTP_ERROR,
     changed=True, exceeded=False, expected=INCONCLUSIVE,
     expected_reason=REASON_GENERATION_CHANGED)

# 5. 证据不足 / 超时 / 残缺 → inconclusive(deadline_exceeded)
case("入口失败+直连超时 -> 证据不足", EV_CONNECT_ERROR, EV_TIMEOUT,
     changed=False, exceeded=True, expected=INCONCLUSIVE, expected_reason=REASON_DEADLINE)
case("入口超时(未到时限也保守不可定位) -> 证据不足", EV_TIMEOUT, EV_SKIPPED,
     changed=False, exceeded=False, expected=INCONCLUSIVE, expected_reason=REASON_DEADLINE)
case("入口 http 错误 + 直连被跳过 -> 证据不足", EV_HTTP_ERROR, EV_SKIPPED,
     changed=False, exceeded=True, expected=INCONCLUSIVE, expected_reason=REASON_DEADLINE)
case("直连成功但身份不符(非换代标志) -> 保守不可定位",
     EV_CONNECT_ERROR, EV_SUCCESS, changed=False, exceeded=False,
     expected=INCONCLUSIVE, expected_reason=REASON_DEADLINE)

failures = 0
for name, fev, dev, changed, exceeded, expected, expected_reason in CASES:
    front = mk(PROBE_FRONT, fev, ok=(fev == EV_SUCCESS),
               identity=True if fev == EV_SUCCESS else None)
    # 直连"成功"但身份不符：evidence 仍是 success、ok=True，仅 identity_matches=False
    if name.startswith("直连成功但身份不符"):
        direct = mk(PROBE_DIRECT, EV_SUCCESS, ok=True, identity=False)
    else:
        direct = mk(PROBE_DIRECT, dev, ok=(dev == EV_SUCCESS),
                    identity=True if dev == EV_SUCCESS else None)
    verdict, reason = decide_verdict(
        front, direct, generation_changed=changed, deadline_exceeded=exceeded
    )
    ok = verdict == expected and (expected_reason is None or reason == expected_reason)
    print(f"[{'PASS' if ok else 'FAIL'}] {name} -> {verdict}/{reason}")
    if not ok:
        failures += 1
        print(f"      expected={expected}/{expected_reason}")

print(f"\n决策表: {len(CASES) - failures}/{len(CASES)} 通过")
sys.exit(1 if failures else 0)
