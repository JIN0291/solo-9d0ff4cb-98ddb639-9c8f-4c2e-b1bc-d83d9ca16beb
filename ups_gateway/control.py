"""FastAPI 控制面：启停 UPS 工作子进程、模拟启动失败、查询故障诊断、查询状态与事件。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .diagnose import Diagnostics
from .events import EventLog
from .relay import FrontRelay
from .supervisor import StartFailed, Supervisor


class StartRequest(BaseModel):
    # true 时拉起的 worker 以失败模式启动（立即非零退出），用于演练启动失败
    simulate_failure: bool = Field(default=False, description="模拟子进程启动失败")
    reason: Optional[str] = Field(default=None, description="可选的操作原因，记入事件日志")


class RestartRequest(BaseModel):
    reason: Optional[str] = None


class DiagnoseRequest(BaseModel):
    timeout_s: float = Field(
        default=8.0,
        ge=0.5,
        le=30.0,
        description="整次诊断的总时限（秒）；等待期间正常查询与启停不受影响",
    )
    reason: Optional[str] = Field(default=None, description="可选的诊断原因，记入事件日志")


class RelayFaultRequest(BaseModel):
    # off(默认) 关闭注入；backend_fail 模拟中继连不上后端（入口 502）；
    # stall 占用入口连接不转发，直到解除或代际退役（演练诊断期间换代）
    mode: str = Field(
        default="off",
        description="中继故障注入：off / backend_fail / stall",
    )
    reason: Optional[str] = None


def create_control_app(
    supervisor: Supervisor,
    events: EventLog,
    relay: Optional[FrontRelay] = None,
    diagnostics: Optional[Diagnostics] = None,
) -> FastAPI:
    app = FastAPI(
        title="UPS 固定端口换代接入服务 - 控制面",
        version="1.0.0",
        description=(
            "前端 UPS 查询端口（默认 8080）在 worker 代际更换期间保持不变；"
            "本控制面负责 start / stop / restart 与模拟启动失败。"
        ),
    )

    @app.get("/", tags=["meta"])
    async def index() -> Dict[str, Any]:
        return {
            "service": "ups-port-keeper-control",
            "endpoints": {
                "health": "GET /healthz",
                "status": "GET /control/status",
                "events": "GET /control/events?limit=100",
                "start": "POST /control/start  body: {\"simulate_failure\": false}",
                "start_failure": "POST /control/simulate-start-failure",
                "stop": "POST /control/stop",
                "restart": "POST /control/restart",
                "diagnose": "POST /control/diagnose  body: {\"timeout_s\": 8}",
                "relay_fault_injection": "POST /control/relay-fault  body: {\"mode\": \"off|backend_fail|stall\"}",
                "ups_query_via_stable_port": "GET http://<host>:8080/ups/status",
                "ups_partial_stream_demo": "GET http://<host>:8080/ups/partial?chunks=40&delay=0.25",
            },
            "docs": "/docs",
        }

    @app.get("/healthz", tags=["meta"])
    async def healthz() -> Dict[str, Any]:
        return {"ok": True, "service": "ups-control", "active": supervisor.active_gid()}

    @app.get("/control/status", tags=["control"])
    async def status() -> Dict[str, Any]:
        payload = supervisor.status()
        if relay is not None:
            payload["relay_fault_mode"] = relay.fault_mode
        return payload

    @app.get("/control/events", tags=["control"])
    async def events_list(limit: int = 100) -> Dict[str, Any]:
        return {"count": len(events.list(limit)), "events": events.list(limit)}

    def _start_failed_response(exc: StartFailed) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": "start_failed",
                "message": str(exc),
                "generation": exc.gid,
                "log_tail": exc.log_tail,
                "active": supervisor.active_gid(),
            },
        )

    @app.post("/control/start", tags=["control"])
    async def start(req: StartRequest) -> Any:
        try:
            gen = await supervisor.start(
                simulate_failure=req.simulate_failure, reason=req.reason
            )
        except StartFailed as exc:
            return _start_failed_response(exc)
        return {
            "ok": True,
            "action": "start",
            "simulate_failure": req.simulate_failure,
            "active": gen.public(),
            "note": "若此前存在旧代际，已完成原子切换并退役；旧代际名下连接已随其退出关闭。",
        }

    @app.post("/control/simulate-start-failure", tags=["control"])
    async def simulate_start_failure(req: Optional[StartRequest] = None) -> Any:
        """显式的"模拟启动失败"接口：等价于 /control/start {"simulate_failure": true}。"""
        reason = req.reason if req is not None else "simulated-start-failure-endpoint"
        try:
            gen = await supervisor.start(simulate_failure=True, reason=reason)
        except StartFailed as exc:
            return _start_failed_response(exc)
        # 理论上失败模式不会就绪；保留防御性返回
        return {"ok": True, "action": "start", "active": gen.public()}

    @app.post("/control/stop", tags=["control"])
    async def stop() -> Dict[str, Any]:
        stopped = await supervisor.stop()
        return {
            "ok": True,
            "action": "stop",
            "stopped_generations": stopped,
            "active": supervisor.active_gid(),
            "front_port_still_accepting": True,
            "waiting_connections": supervisor.waiting_count(),
            "note": "active 已撤下；前端固定端口继续接受新连接并在有界队列中等待。",
        }

    @app.post("/control/restart", tags=["control"])
    async def restart(req: Optional[RestartRequest] = None) -> Any:
        """显式的 停旧 -> 空档排队 -> 启新 换代流程（用于演示无就绪窗口）。"""
        reason = req.reason if req is not None else "restart"
        stopped = await supervisor.stop()
        try:
            gen = await supervisor.start(reason=reason)
        except StartFailed as exc:
            return _start_failed_response(exc)
        return {
            "ok": True,
            "action": "restart",
            "stopped_generations": stopped,
            "active": gen.public(),
        }

    @app.post("/control/diagnose", tags=["diagnose"])
    async def diagnose(req: DiagnoseRequest) -> Any:
        """查询故障诊断：固定入口 + 回环直连两路实测 /ups/status。

        诊断不持有启停控制锁，等待证据期间正常查询与 start/stop 均可并发；
        结论与每路探测的实测结果、能确认的 worker 进程号一并返回。
        """
        if diagnostics is None:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error": "diagnostics_unavailable",
                    "message": "诊断组件未装配（relay 未注入控制面）",
                },
            )
        return await diagnostics.run(req.timeout_s, reason=req.reason)

    @app.post("/control/relay-fault", tags=["diagnose"])
    async def relay_fault(req: RelayFaultRequest) -> Any:
        """中继链路故障注入开关（演练用；等价定位见 diagnose 的 gateway_link_suspect）。"""
        if relay is None:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "error": "relay_unavailable",
                    "message": "中继组件未注入控制面",
                },
            )
        mode = None if req.mode in ("off", "", "none") else req.mode
        if mode not in (None, "backend_fail", "stall"):
            return JSONResponse(
                status_code=422,
                content={
                    "ok": False,
                    "error": "bad_fault_mode",
                    "message": "mode 只支持 off / backend_fail / stall",
                    "received": req.mode,
                },
            )
        relay.set_fault_mode(mode)
        return {
            "ok": True,
            "action": "relay-fault",
            "relay_fault_mode": relay.fault_mode,
            "reason": req.reason,
            "note": (
                "backend_fail=入口经中继连后端失败(502)；stall=入口连接挂起直到解除或代际退役；"
                "off=恢复正常裸字节中继。"
            ),
        }

    return app
