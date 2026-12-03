# API 样例：UPS 固定端口换代接入服务

默认地址（Docker Compose）：

- UPS 查询前端固定端口：`http://localhost:8080`（**换 worker 进程时端口不变**）
- FastAPI 控制面：`http://localhost:8000`（交互式文档 `http://localhost:8000/docs`）

宿主机端口被占用时，可用环境变量覆盖宿主机映射：
`UPS_FRONT_HOST_PORT=18080 UPS_CONTROL_HOST_PORT=18000 docker compose up --build -d`。

下面命令中的 `$F` 表示前端地址、`$C` 表示控制面地址：

```bash
F=http://localhost:8080
C=http://localhost:8000
```

---

## 1. 查看控制面状态（当前代际 / PID / 队列 / 计数器）

```bash
curl -s $C/control/status | python3 -m json.tool
```

关键字段：

```json
{
  "front": {"host": "0.0.0.0", "port": 8080},
  "active": {
    "generation": "gen-001-aaaaaaaa",
    "pid": 1234,
    "state": "ready",
    "port": 51234,
    "active_connections": 0,
    "closed_connections": 0
  },
  "waiting_connections": 0,
  "queue": {"max_waiting": 16, "wait_timeout_s": 5.0},
  "counters": {"starts_ok": 1, "starts_failed": 0, "queue_rejected": 0,
               "wait_timeouts": 0, "connections_dispatched": 1,
               "connections_closed_on_generation_exit": 0}
}
```

## 2. 经固定端口查询 UPS 样例状态（返回样例数据 + worker 进程号）

```bash
curl -s -i $F/ups/status
```

响应（注意 `pid` 与响应头 `X-Ups-Pid`；换代后该 PID 变化，端口不变）：

```http
HTTP/1.1 200 OK
content-type: application/json
x-ups-pid: 1234
x-ups-generation: gen-001-aaaaaaaa

{"service":"ups-status","sample":true,"generation":"gen-001-aaaaaaaa","pid":1234,
 "ups":{"model":"APC Smart-UPS SMT3000 (样例)","state":"online",
        "battery":{"capacity_pct":97,"runtime_min":42},
        "output":{"voltage_v":230.1,"load_w":1820,"load_pct":61}}}
```

## 3. 更换服务进程（滚动换代：新进程就绪后原子切换，再退役旧进程）

```bash
curl -s -X POST $C/control/start \
  -H 'Content-Type: application/json' \
  -d '{"reason":"nightly-replace"}' | python3 -m json.tool

# 同一端口再查一次：PID 已变成新子进程
curl -s $F/ups/status | grep -o '"pid":[0-9]*'
```

流程：分配回环空闲端口 → 拉起 `python -m ups_gateway.worker` → 轮询
`/healthz` → 原子切换 active → 关闭旧代际名下连接 → SIGTERM 旧进程
（宽限 `UPS_STOP_GRACE` 秒后 SIGKILL 进程组）。

## 4. 停止服务（撤下 active；固定端口继续接受连接并排队）

```bash
curl -s -X POST $C/control/stop | python3 -m json.tool
```

停止后立刻发查询，请求会在网关内有界等待新进程：

```bash
# 终端 A：5 个并发查询，全部挂起等待
for i in 1 2 3 4 5; do curl -s --max-time 20 $F/ups/status -o /tmp/q$i.json & done
# 另一个终端看队列长度
curl -s $C/control/status | grep waiting_connections
# 拉起新进程，排队请求随即全部得到应答（PID 相同且为新代际）
curl -s -X POST $C/control/start -H 'Content-Type: application/json' -d '{}'
wait
for i in 1 2 3 4 5; do echo "q$i: $(grep -o '"pid":[0-9]*' /tmp/q$i.json | head -1)"; done
```

## 5. 队列排满 → 立即拒绝（503 queue_full）

队列上限由 `UPS_MAX_WAITING` 控制（Compose 默认 16；自测实例常用 3）。
当未分派连接数达到上限，新连接立即收到：

```http
HTTP/1.1 503 Service Unavailable
Content-Type: application/json; charset=utf-8
Connection: close
Retry-After: 1

{"ok":false,"error":"queue_full",
 "message":"UPS 接入队列已满（最多 16 个未分派连接）；请稍后重试，或由客户端设置更短的超时。"}
```

客户端也可以不等网关，自行超时：`curl --max-time 2 $F/ups/status`。

## 6. 等待超时 → 503 no_ready_worker

没有就绪进程且排队超过 `UPS_WAIT_TIMEOUT`（Compose 默认 5s）时：

```bash
curl -s -w '\nHTTP %{http_code} 耗时 %{time_total}s\n' --max-time 12 $F/ups/status
```

```json
{"ok":false,"error":"no_ready_worker",
 "message":"5s 内没有就绪的 UPS 工作进程；前端端口始终在线并已接收本连接，可稍后重试。"}
```

## 7. 模拟启动失败

```bash
# 方式一：/start 带 simulate_failure
curl -s -w '\nHTTP %{http_code}\n' -X POST $C/control/start \
  -H 'Content-Type: application/json' \
  -d '{"simulate_failure":true}'

# 方式二：专用接口
curl -s -w '\nHTTP %{http_code}\n' -X POST $C/control/simulate-start-failure \
  -H 'Content-Type: application/json' -d '{}'
```

worker 以 `UPS_FAIL_START=1` 启动，打印
`simulated startup failure: UPS controller handshake timeout` 并非零退出；
控制面返回 500 并带回子进程日志：

```json
{"ok":false,"error":"start_failed",
 "message":"worker gen-004-... 未在 15s 内就绪（模拟启动失败）",
 "generation":"gen-004-...",
 "log_tail":["[stderr] [worker gen-004-... pid=887] simulated startup failure: ..."],
 "active":"gen-003-..."}
```

- 若此前有 active 代际，**失败的启动不会替换它**，现有服务不受影响；
- 若此前已 stop（active 为 null），前端连接继续排队/超时返回 503；
- 随后正常 `POST /control/start` 即可恢复。

## 8. 显式 restart（停旧 → 空档排队 → 启新）

```bash
curl -s -X POST $C/control/restart -H 'Content-Type: application/json' -d '{"reason":"manual"}'
```

## 9. 半截响应途中换代（验证不续写）

worker 提供慢速分块流端点（每块带 `seq` 与本进程 PID/代际，最后才有 `done`）：

```bash
# 先开一个慢流（300 块、每块 0.2s），读到若干块后，另开终端触发换代：
curl -sN "$F/ups/partial?chunks=300&delay=0.2"
curl -s -X POST $C/control/start -H 'Content-Type: application/json' -d '{}'
```

预期：旧连接在旧代际退役时被关闭，curl 看到流中途断开（没有结尾
`{"done":true}`）；**这条连接上不会出现新进程的 PID/字节**；新开
`/ups/status` 则返回新 PID。全自动断言见 `scripts/e2e_check.py` 场景 3。

## 10. 事件审计

```bash
curl -s "$C/control/events?limit=100" | python3 -m json.tool
```

关键事件类型：`gateway_listening`、`worker_spawned`、`worker_ready`、
`active_swapped`、`worker_stopping`、`generation_connections_closed`、
`worker_stopped`、`worker_exited`、`start_failed`、`queue_rejected`、
`wait_timeout`、`connection_dispatched`、`connection_pump_end`、
`diagnose_started`、`diagnose_finished`、`relay_fault_mode_changed`。

## 11. 查询故障诊断（值班排障：该从哪一段查起）

`POST /control/diagnose` 在调用方给定的总时限 `timeout_s`（0.5–30s，默认 8s）内，
沿两条路径各实测一次 `GET /ups/status`，**不持有启停锁，等待期间正常查询与
start/stop 都可并发**：

- `front`：经固定查询端口 `$F`（网关入口链路：排队 → 钉定代际 → 裸字节中继）；
- `direct`：绕过网关，回环直连诊断开始时锚定的**同一个现役 worker 进程**。

只有收到"完整成功响应"（HTTP 200、合法完整 JSON、含 `pid`/`ups`、响应正常结束、
且 pid/代际与现役进程一致）才算成功。回包附每路探测的实测证据与能确认的进程号。

### 11.1 链路正常

```bash
curl -s -X POST $C/control/diagnose \
  -H 'Content-Type: application/json' \
  -d '{"timeout_s": 5, "reason": "nightly-check"}' | python3 -m json.tool
```

```json
{
  "ok": true,
  "diagnosis": "healthy",
  "locatable": true,
  "reason_code": null,
  "message": "固定查询端口实测 /ups/status 成功，现役进程 gen-001-…（pid=1234）返回完整状态，整条查询链路正常。",
  "anchor": {"generation": "gen-001-…", "pid": 1234, "listen": "127.0.0.1:54213"},
  "active_now": {"generation": "gen-001-…", "pid": 1234},
  "confirmed_pid": 1234,
  "generation_changed": false,
  "deadline_exceeded": false,
  "timeout_s": 5.0,
  "elapsed_s": 0.004,
  "probes": {
    "front":  {"route": "front",  "target": "127.0.0.1:8080", "evidence": "success",
               "http_status": 200, "pid": 1234, "identity_matches": true, "ok": true},
    "direct": {"route": "direct", "target": "127.0.0.1:54213", "evidence": "skipped",
               "error": "入口已拿到现役进程的完整成功响应，按短路规则不再直连"}
  }
}
```

### 11.2 入口失败、直连正常 → 先查网关链路

先用演练开关把中继到后端的连接打断（生产排障时这一步对应真实的中继/链路故障）：

```bash
# 演练注入：中继分派后"连不上"后端，入口查询收到 502 backend_unreachable
curl -s -X POST $C/control/relay-fault \
  -H 'Content-Type: application/json' -d '{"mode": "backend_fail"}'
curl -s -o /dev/null -w '入口查询 HTTP %{http_code}\n' $F/ups/status   # HTTP 502

# 诊断：入口明确失败，但直连同一进程能读到完整状态
curl -s -X POST $C/control/diagnose -H 'Content-Type: application/json' \
  -d '{"timeout_s": 6}' | python3 -m json.tool
```

```json
{
  "diagnosis": "gateway_link_suspect",
  "locatable": true,
  "message": "固定端口入口探测失败，但绕过网关直连现役进程 gen-001-…（pid=1234）能读到完整 UPS 状态：工作进程本身正常，请优先检查网关链路（中继转发、排队等待、连接管理等）。",
  "confirmed_pid": 1234,
  "probes": {
    "front":  {"evidence": "http_error", "http_status": 502,
               "body_excerpt": "{\"ok\": false, \"error\": \"backend_unreachable\", …"},
    "direct": {"evidence": "success", "http_status": 200, "pid": 1234,
               "identity_matches": true, "ok": true}
  }
}
```

### 11.3 两路都明确失败 → 工作进程的查询本身失败

入口与回环直连对**同一个现役进程**都拿到明确失败证据（HTTP 非 200 / 200 但响应体
残缺 / 连接被拒 / 响应身份不符）时：

```json
{
  "diagnosis": "worker_query_failed",
  "locatable": true,
  "message": "固定端口入口与回环直连对同一现役进程 gen-001-…（pid=1234）的 /ups/status 探测均明确失败：网关入口与直连现象一致，工作进程的查询本身失败，请先排查 worker / UPS 设备侧。",
  "probes": {"front": {"evidence": "connect_error", …},
             "direct": {"evidence": "http_error", "http_status": 500, …}}
}
```

### 11.4 无法定位（不猜测）：时限耗尽 / 期间换代

- 到 `timeout_s` 仍缺关键证据（任一路超时或只拿到截断响应）→
  `inconclusive / deadline_exceeded`，可加大 `timeout_s` 重试；
- 整个时限内没有就绪现役进程 → `inconclusive / no_active_worker`；
- 诊断期间发生换代 / 停止 / 崩溃，两路结果归不到同一个现役进程 →
  `inconclusive / generation_changed`，回包同时给出锚定的旧进程号与现役新进程号。

```bash
# 演练"探测中换代"：stall 让入口探测挂起，另开终端触发 start 换代
curl -s -X POST $C/control/relay-fault -H 'Content-Type: application/json' -d '{"mode": "stall"}'
curl -s -X POST $C/control/diagnose -H 'Content-Type: application/json' -d '{"timeout_s": 12}' &
sleep 2
curl -s -X POST $C/control/start -H 'Content-Type: application/json' -d '{"reason": "cutover"}'
wait
# → {"diagnosis": "inconclusive", "reason_code": "generation_changed",
#    "anchor": {"pid": 1234, …}, "active_now": {"pid": 1289, …}, "generation_changed": true}

# 解除演练注入
curl -s -X POST $C/control/relay-fault -H 'Content-Type: application/json' -d '{"mode": "off"}'
```

`relay-fault` 的 `mode` 仅支持 `off`（默认，恢复正常中继）、`backend_fail`
（入口 502）、`stall`（入口挂起直到解除或代际退役）；非法值返回 422。
`/control/status` 中的 `relay_fault_mode` 字段可随时查看当前注入状态。

## 一键演示与全自动自测

```bash
# 交互式 curl 走查（对 docker compose 起的栈）
bash scripts/demo.sh

# 对已运行的 Compose 栈跑 41 项原始 TCP + HTTP 全链路断言
python3 scripts/e2e_check.py --mode target \
  --control-url http://localhost:8000 \
  --front-host 127.0.0.1 --front-port 8080

# 或让脚本自拉起一个紧凑参数的隔离实例（本机装了 fastapi/uvicorn 即可，无需 Docker）
python3 scripts/e2e_check.py --mode spawn
```
