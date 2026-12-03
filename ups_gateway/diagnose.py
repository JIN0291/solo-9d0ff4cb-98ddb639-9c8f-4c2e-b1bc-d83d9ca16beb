"""查询故障诊断：沿"固定入口"与"回环直连"两路实测 /ups/status，给出排障起点。

值班员看到 UPS 查询失败时，需要判断问题出在哪一段：

- 经固定查询端口（FrontRelay，默认 8080）实测一次 `GET /ups/status`，
  只要收到现役进程的**完整成功响应**（HTTP 200、合法 JSON、可解析出 pid/ups、
  响应正常结束、且 pid/代际与现役进程一致），即可报告链路正常；
- 入口失败时，再**直连同一个现役进程**的回环端口测一次：
  - 直连能读到完整状态 → 工作进程本身没问题，故障在网关链路（中继/排队/连接管理）；
  - 直连也明确失败 → 工作进程的查询本身就失败，先查 worker / UPS 设备侧；
- 调用方给定整次诊断的时限（deadline）。诊断期间**不持有控制锁、不阻塞
  正常查询与启停**；到时限仍拿不到关键证据，或诊断期间发生换代（两路结果
  无法归到同一个现役进程），只返回无法定位并说明原因，绝不猜测。

所有判定逻辑集中在 `decide_verdict`（纯函数，便于决策表测试），
网络探测在 `Diagnostics.run` 中用 asyncio 裸 socket 完成，不引入第三方依赖。
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from .events import EventLog
from .supervisor import Generation, Supervisor

PROBE_FRONT = "front"    # 经固定查询端口（网关入口链路）
PROBE_DIRECT = "direct"  # 绕过网关，回环直连现役 worker 进程

# 结论码（结论分两级：可定位 / 无法定位）
HEALTHY = "healthy"                         # 可定位：整条链路正常
GATEWAY_LINK_SUSPECT = "gateway_link_suspect"  # 可定位：入口失败、直连正常 → 查网关链路
WORKER_QUERY_FAILED = "worker_query_failed"    # 可定位：两路都明确失败 → 查工作进程
INCONCLUSIVE = "inconclusive"               # 无法定位（证据不足 / 期间换代）

# 无法定位的原因码
REASON_DEADLINE = "deadline_exceeded"          # 到时限仍缺关键证据
REASON_GENERATION_CHANGED = "generation_changed"  # 换代导致两路结果不归同一进程
REASON_NO_ACTIVE = "no_active_worker"          # 时限内一直没有现役进程

# 单路探测的证据分类
EV_SUCCESS = "success"          # 完整成功响应
EV_HTTP_ERROR = "http_error"    # 收到完整 HTTP 响应但状态码非 200
EV_BAD_PAYLOAD = "bad_payload"  # HTTP 200 但响应体不完整 / 不是合法状态 JSON
EV_IDENTITY_MISMATCH = "identity_mismatch"  # 响应不属于被诊断的现役进程
EV_CONNECT_ERROR = "connect_error"   # 连接被拒 / 不可达 / 中继明确报错
EV_TIMEOUT = "timeout"               # 本路在剩余时限内未完成
EV_SKIPPED = "skipped"               # 短路成功，无需发起该路探测


@dataclass
class ProbeOutcome:
    """一路探测的实测结果（原样回包，不做修饰）。"""

    route: str
    target: str
    evidence: str
    ok: bool = False
    http_status: Optional[int] = None
    pid: Optional[int] = None
    generation: Optional[str] = None
    identity_matches: Optional[bool] = None
    error: Optional[str] = None
    elapsed_s: float = 0.0
    timed_out: bool = False
    body_excerpt: Optional[str] = None

    def public(self) -> Dict[str, Any]:
        return {
            "route": self.route,
            "target": self.target,
            "evidence": self.evidence,
            "ok": self.ok,
            "http_status": self.http_status,
            "pid": self.pid,
            "generation": self.generation,
            "identity_matches": self.identity_matches,
            "error": self.error,
            "elapsed_s": round(self.elapsed_s, 3),
            "timed_out": self.timed_out,
            "body_excerpt": self.body_excerpt,
        }


def skipped_probe(route: str, target: str, note: str) -> ProbeOutcome:
    return ProbeOutcome(
        route=route,
        target=target,
        evidence=EV_SKIPPED,
        error=note,
    )


def decide_verdict(
    front: ProbeOutcome,
    direct: Optional[ProbeOutcome],
    *,
    generation_changed: bool,
    deadline_exceeded: bool,
) -> Tuple[str, Optional[str]]:
    """根据两路实测结果与过程标志给出结论（纯函数）。

    优先级（保守优先，证据不足时宁可不可定位）：

    1. 期间换代 → inconclusive/generation_changed；
    2. 入口完整成功 → healthy（直连短路跳过）；
    3. 两路都有明确失败证据 → worker_query_failed；
    4. 入口明确失败、直连完整成功且身份一致 → gateway_link_suspect；
    5. 其余（任一路超时/残缺等证据不足，或到时限）→ inconclusive/deadline_exceeded。
    """
    if generation_changed:
        return INCONCLUSIVE, REASON_GENERATION_CHANGED
    if front.evidence == EV_SUCCESS and front.ok:
        return HEALTHY, None

    front_explicit_fail = front.evidence in (
        EV_HTTP_ERROR,
        EV_BAD_PAYLOAD,
        EV_IDENTITY_MISMATCH,
        EV_CONNECT_ERROR,
    )
    direct_ok = (
        direct is not None
        and direct.evidence == EV_SUCCESS
        and direct.ok
        and direct.identity_matches is True
    )
    direct_explicit_fail = direct is not None and direct.evidence in (
        EV_HTTP_ERROR,
        EV_BAD_PAYLOAD,
        EV_IDENTITY_MISMATCH,
        EV_CONNECT_ERROR,
    )

    if front_explicit_fail and direct_explicit_fail:
        return WORKER_QUERY_FAILED, None
    if front_explicit_fail and direct_ok:
        return GATEWAY_LINK_SUSPECT, None

    reason = REASON_DEADLINE
    return INCONCLUSIVE, reason


def _verdict_message(
    verdict: str,
    reason: Optional[str],
    anchor: Optional[Generation],
) -> str:
    gid = anchor.gid if anchor is not None else None
    pid = anchor.pid if anchor is not None else None
    if verdict == HEALTHY:
        return (
            f"固定查询端口实测 /ups/status 成功，现役进程 {gid}（pid={pid}）"
            "返回完整状态，整条查询链路正常。"
        )
    if verdict == GATEWAY_LINK_SUSPECT:
        return (
            f"固定端口入口探测失败，但绕过网关直连现役进程 {gid}（pid={pid}）"
            "能读到完整 UPS 状态：工作进程本身正常，请优先检查网关链路"
            "（中继转发、排队等待、连接管理等）。"
        )
    if verdict == WORKER_QUERY_FAILED:
        return (
            f"固定端口入口与回环直连对同一现役进程 {gid}（pid={pid}）的"
            " /ups/status 探测均明确失败：网关入口与直连现象一致，"
            "工作进程的查询本身失败，请先排查 worker / UPS 设备侧。"
        )
    # inconclusive
    if reason == REASON_GENERATION_CHANGED:
        return (
            "诊断等待期间现役 worker 进程发生了更换或退出（换代 / 停止 / 崩溃），"
            "两路探测结果无法归到同一个现役进程，本次结论不可采信；"
            "请在进程状态稳定后重新发起诊断。"
        )
    if reason == REASON_NO_ACTIVE:
        return (
            "整个诊断时限内没有就绪的现役 worker 进程，两路探测均无条件发起，"
            "无法定位查询故障段；请先通过 /control/start 恢复工作进程后再诊断。"
        )
    return (
        "到达调用方给定的诊断时限仍缺少足以定位故障段的证据"
        "（存在超时或未完成的探测），不做猜测；可加大 timeout_s 后重试。"
    )


async def _read_until_close(
    reader: asyncio.StreamReader,
    timeout: float,
    max_bytes: int = 1 << 20,
) -> bytes:
    """在 timeout 内读到对端关闭或字节上限；超时抛 asyncio.TimeoutError。"""
    chunks = []
    total = 0
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        chunk = await asyncio.wait_for(reader.read(65536), timeout=remaining)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    return b"".join(chunks)


def _parse_response(raw: bytes) -> Tuple[Optional[int], Dict[str, str], bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status: Optional[int] = None
    if lines and lines[0].startswith(b"HTTP/"):
        try:
            status = int(lines[0].split(b" ", 2)[1])
        except (IndexError, ValueError):
            status = None
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        if key:
            headers[key.decode("ascii", "ignore").strip().lower()] = value.decode(
                "utf-8", "replace"
            ).strip()
    return status, headers, body


class Diagnostics:
    """诊断执行器：与控制面/中继同事件循环，不持有控制锁。"""

    def __init__(
        self,
        settings: Any,
        supervisor: Supervisor,
        events: EventLog,
    ) -> None:
        self.s = settings
        self.sup = supervisor
        self.events = events

    async def _probe(
        self,
        route: str,
        host: str,
        port: int,
        *,
        anchor: Generation,
        remaining: float,
    ) -> ProbeOutcome:
        target = f"{host}:{port}"
        outcome = ProbeOutcome(route=route, target=target, evidence=EV_TIMEOUT)
        start = time.monotonic()
        writer: Optional[asyncio.StreamWriter] = None
        try:
            connect_timeout = min(max(remaining, 0.05), 3.0)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=connect_timeout,
            )
            writer.write(
                b"GET /ups/status HTTP/1.1\r\n"
                + f"Host: {host}:{port}\r\n".encode("ascii")
                + b"Connection: close\r\n"
                + b"Accept: application/json\r\n\r\n"
            )
            await writer.drain()
            try:
                raw = await _read_until_close(reader, timeout=max(remaining, 0.05))
            except asyncio.TimeoutError:
                outcome.evidence = EV_TIMEOUT
                outcome.timed_out = True
                outcome.error = "读取完整响应超过诊断剩余时限"
                return outcome
        except asyncio.TimeoutError:
            outcome.evidence = EV_TIMEOUT
            outcome.timed_out = True
            outcome.error = "建立连接超过诊断剩余时限"
            return outcome
        except OSError as exc:
            outcome.evidence = EV_CONNECT_ERROR
            outcome.error = repr(exc)
            return outcome
        except Exception as exc:  # noqa: BLE001 - 探测不能抛出，必须落成证据
            outcome.evidence = EV_CONNECT_ERROR
            outcome.error = repr(exc)
            return outcome
        finally:
            outcome.elapsed_s = time.monotonic() - start
            if writer is not None:
                try:
                    writer.close()
                except Exception:  # noqa: BLE001
                    pass

        # 中继在排队超时 / 后端不可达 / 队列满时会回标准 JSON 错误，
        # 同样按"明确的 HTTP 失败响应"处理。
        try:
            status, _headers, body = _parse_response(raw)
        except Exception as exc:  # noqa: BLE001
            outcome.evidence = EV_BAD_PAYLOAD
            outcome.error = f"响应无法按 HTTP 解析: {exc!r}"
            outcome.body_excerpt = raw[:200].decode("utf-8", "replace")
            return outcome

        if status is None:
            # 没拿到任何合法 HTTP 状态行：连接被挂起/截断/对端无应答，
            # 属于"不完整证据"而非明确失败，决策时按证据不足保守处理。
            outcome.evidence = EV_TIMEOUT
            outcome.timed_out = True
            outcome.error = "未收到完整 HTTP 响应（连接被挂起或在响应前关闭）"
            outcome.body_excerpt = raw[:200].decode("utf-8", "replace")
            return outcome
        outcome.http_status = status

        if status != 200:
            outcome.evidence = EV_HTTP_ERROR
            outcome.error = f"HTTP {status}"
            outcome.body_excerpt = body[:200].decode("utf-8", "replace")
            return outcome

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            outcome.evidence = EV_BAD_PAYLOAD
            outcome.error = f"200 响应体不是合法完整 JSON: {exc!r}"
            outcome.body_excerpt = body[:200].decode("utf-8", "replace")
            return outcome
        if not isinstance(payload, dict) or "ups" not in payload or "pid" not in payload:
            outcome.evidence = EV_BAD_PAYLOAD
            outcome.error = "200 JSON 缺少 /ups/status 必备字段（pid / ups）"
            outcome.body_excerpt = body[:200].decode("utf-8", "replace")
            return outcome

        resp_pid = payload.get("pid")
        resp_gid = payload.get("generation")
        outcome.pid = resp_pid if isinstance(resp_pid, int) else None
        outcome.generation = resp_gid if isinstance(resp_gid, str) else None
        matches = (
            outcome.pid == anchor.pid and outcome.generation == anchor.gid
        )
        outcome.identity_matches = matches
        if not matches:
            # 响应属于另一个进程：换代已经发生，按身份不符记录，
            # 由上层统一归并为 generation_changed，绝不混作同一进程的证据。
            outcome.evidence = EV_IDENTITY_MISMATCH
            outcome.error = (
                f"响应来自 {outcome.generation}（pid={outcome.pid}），"
                f"被诊断现役进程为 {anchor.gid}（pid={anchor.pid}）"
            )
            return outcome

        outcome.evidence = EV_SUCCESS
        outcome.ok = True
        return outcome

    async def _wait_active(self, deadline: float) -> Optional[Generation]:
        """在剩余时限内等待一个就绪现役进程；超时返回 None。"""
        while True:
            active = self.sup.active_generation()
            if active is not None and active.ready:
                return active
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                return await self.sup.wait_for_active(min(remaining, 0.5))
            except Exception:  # noqa: BLE001 - WaitTimeout 后继续轮询直到总时限
                if deadline - time.monotonic() <= 0:
                    return None
                await asyncio.sleep(0.1)

    async def run(self, timeout_s: float, *, reason: Optional[str] = None) -> Dict[str, Any]:
        started_mono = time.monotonic()
        started_wall = time.time()
        deadline = started_mono + timeout_s
        self.events.add(
            "diagnose_started",
            timeout_s=timeout_s,
            reason=reason,
        )

        anchor = await self._wait_active(deadline)
        if anchor is None:
            probes: Dict[str, ProbeOutcome] = {}
            verdict, vreason = INCONCLUSIVE, REASON_NO_ACTIVE
            message = _verdict_message(verdict, vreason, None)
            return self._response(
                verdict, vreason, message, anchor=None, probes=probes,
                started_wall=started_wall, started_mono=started_mono,
                deadline=deadline, generation_changed=False,
                deadline_exceeded=True, reason_req=reason,
            )

        anchor_gid = anchor.gid
        # 网关自身发起的入口探测走回环：监听 0.0.0.0 时不能拿 0.0.0.0 当连接目标
        front_host = "127.0.0.1" if self.s.front_host in ("0.0.0.0", "::") else self.s.front_host
        front_target = f"{front_host}:{self.s.front_port}"
        direct_target = f"{self.s.worker_host}:{anchor.port}"

        # 第一路：固定查询端口（网关入口）。诊断期间不持控制锁，
        # 正常查询与 start/stop 可并发进行；换代由下面的身份/active 核对发现。
        front = await self._probe(
            PROBE_FRONT,
            front_host,
            self.s.front_port,
            anchor=anchor,
            remaining=deadline - time.monotonic(),
        )

        generation_changed = self._anchor_lost(anchor_gid) or (
            front.evidence == EV_IDENTITY_MISMATCH
        )

        # 第二路：仅在入口未拿到完整成功、且仍有时间、未换代时直连同一进程。
        direct: Optional[ProbeOutcome] = None
        if front.evidence == EV_SUCCESS and front.ok and not generation_changed:
            direct = skipped_probe(
                PROBE_DIRECT,
                direct_target,
                "入口已拿到现役进程的完整成功响应，按短路规则不再直连",
            )
        elif generation_changed:
            direct = skipped_probe(
                PROBE_DIRECT,
                direct_target,
                "诊断期间已换代，直连结果无法与入口结果归到同一进程，跳过",
            )
        elif deadline - time.monotonic() > 0:
            direct = await self._probe(
                PROBE_DIRECT,
                self.s.worker_host,
                anchor.port,
                anchor=anchor,
                remaining=deadline - time.monotonic(),
            )
            if direct.evidence == EV_IDENTITY_MISMATCH or self._anchor_lost(anchor_gid):
                generation_changed = True
        else:
            direct = skipped_probe(
                PROBE_DIRECT,
                direct_target,
                "诊断时限已用尽，直连探测未及发起",
            )

        deadline_exceeded = time.monotonic() >= deadline - 0.01 or (
            front.timed_out or (direct is not None and direct.timed_out)
        )
        verdict, vreason = decide_verdict(
            front,
            direct,
            generation_changed=generation_changed,
            deadline_exceeded=deadline_exceeded,
        )
        message = _verdict_message(verdict, vreason, anchor)

        probes = {PROBE_FRONT: front}
        if direct is not None:
            probes[PROBE_DIRECT] = direct
        return self._response(
            verdict, vreason, message, anchor=anchor, probes=probes,
            started_wall=started_wall, started_mono=started_mono,
            deadline=deadline, generation_changed=generation_changed,
            deadline_exceeded=deadline_exceeded, reason_req=reason,
        )

    def _anchor_lost(self, anchor_gid: str) -> bool:
        """现役进程是否已不是诊断开始时锚定的那一代（stop / 换代 / 崩溃）。"""
        active = self.sup.active_generation()
        return active is None or active.gid != anchor_gid

    def _response(
        self,
        verdict: str,
        reason: Optional[str],
        message: str,
        *,
        anchor: Optional[Generation],
        probes: Dict[str, ProbeOutcome],
        started_wall: float,
        started_mono: float,
        deadline: float,
        generation_changed: bool,
        deadline_exceeded: bool,
        reason_req: Optional[str],
    ) -> Dict[str, Any]:
        active_now = self.sup.active_generation()
        elapsed = time.monotonic() - started_mono
        locatable = verdict in (HEALTHY, GATEWAY_LINK_SUSPECT, WORKER_QUERY_FAILED)
        result: Dict[str, Any] = {
            "ok": True,
            "diagnosis": verdict,
            "locatable": locatable,
            "reason_code": reason,
            "message": message,
            "anchor": (
                {
                    "generation": anchor.gid,
                    "pid": anchor.pid,
                    "listen": f"127.0.0.1:{anchor.port}",
                }
                if anchor is not None
                else None
            ),
            "active_now": (
                {"generation": active_now.gid, "pid": active_now.pid}
                if active_now is not None
                else None
            ),
            "confirmed_pid": anchor.pid if anchor is not None else None,
            "generation_changed": generation_changed,
            "deadline_exceeded": deadline_exceeded,
            "timeout_s": round(deadline - started_mono, 3),
            "elapsed_s": round(elapsed, 3),
            "requested_reason": reason_req,
            "started_at": round(started_wall, 3),
            "probes": {name: p.public() for name, p in probes.items()},
        }
        self.events.add(
            "diagnose_finished",
            verdict=verdict,
            reason_code=reason,
            anchor_generation=anchor.gid if anchor is not None else None,
            anchor_pid=anchor.pid if anchor is not None else None,
            generation_changed=generation_changed,
            deadline_exceeded=deadline_exceeded,
            elapsed_s=round(elapsed, 3),
            front_evidence=probes[PROBE_FRONT].evidence if PROBE_FRONT in probes else None,
            direct_evidence=probes[PROBE_DIRECT].evidence if PROBE_DIRECT in probes else None,
        )
        return result
