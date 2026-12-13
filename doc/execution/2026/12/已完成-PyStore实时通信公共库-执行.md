# PyStore 实时通信公共库 执行文档

> 日期: 2026-12-10
> 设计依据: `py-store/pyproject.toml`、`py-store/src/py_store/` 全量检索、`doc/design/2026/10/store接入分析-文档二-需store家族扩展完成的场景.md` C4
> 性质: 代码执行文档（AI 照此执行）

## 1. 目标（验收标准）

1. 核实并保持 `storepy` 核心零 Web 框架依赖；新增独立分发 `storepy-realtime 0.1.0`，导入名 `storepy_realtime`。
2. 提供进程内主题总线：精确主题发布/订阅、多主题订阅、有界队列、慢消费者显式错误并断开、关闭时清理。
3. SSE 与 WebSocket 均可独立通过 extras 安装；均支持主题解析、逐主题鉴权、心跳、断连清理和错误帧。
4. 至少 20 个自动化用例通过，覆盖正常收发、鉴权拒绝、非法主题、队列溢出、心跳/格式化、关闭清理；`ruff` 与 `mypy` 通过。
5. 明确边界：不自动挂钩 CRUD；不提供跨进程 Pub/Sub、持久化、历史回放或断线补发。

## 2. 涉及端 × 角色

| 端 | 是否涉及 | 角色 | 说明 |
|---|---|---|---|
| `py-store` 核心 | 否 | - | 不改 CRUD、schema、权限与 `storepy` 依赖，避免数据层承担传输职责 |
| `py-store/realtime` | 是 | 公共库 | 新增独立包，SSE/WebSocket 共用总线 |
| FastAPI/Starlette 宿主 | 是 | 使用方 | 通过工厂或 `install_realtime` 挂载；鉴权由宿主注入 |

## 3. 迁移与移除清单

### 3.1 新增清单

| 新增项 | 所在文件/模型 | 说明 |
|---|---|---|
| 包配置 | `realtime/pyproject.toml`、`realtime/README.md` | 独立分发；`sse`/`websocket` extras；开发测试依赖 |
| 事件与总线 | `realtime/src/storepy_realtime/bus.py` | `RealtimeEvent`、`RealtimeBroker`、`Subscription`、错误类型 |
| SSE | `realtime/src/storepy_realtime/sse.py` | `create_sse_endpoint`、`format_sse` |
| WebSocket | `realtime/src/storepy_realtime/websocket.py` | `create_websocket_endpoint` |
| 安装门面 | `realtime/src/storepy_realtime/asgi.py` | `install_realtime` |
| 公共导出 | `realtime/src/storepy_realtime/__init__.py` | 仅导出无 Web 依赖的核心 API |
| 测试 | `realtime/tests/test_bus.py`、`test_sse.py`、`test_websocket.py` | 总线及两种传输闭环 |

### 3.2 修改清单

无。`storepy/pyproject.toml` 与现有 `py_store` 源码均不修改。

### 3.3 删除清单

无。

## 4. 详细执行契约

### 4.1 主题与事件

- 主题正则：`^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`；一次连接最多 16 个主题；不支持通配符。
- `RealtimeEvent(topic: str, data: Any, event: str = "message", event_id: str | None = None)`。
- `event`、`event_id` 不得含 `\r`、`\n`、NUL；`data` 必须可 JSON 序列化，否则发布显式报错。
- 鉴权签名：`authorize(conn, topic) -> bool | Awaitable[bool]`；必须由使用方传入，不提供默认放行实现。
- 主题解析签名：`resolve_topics(conn) -> str | Iterable[str] | Awaitable[...]`；默认读取重复查询参数 `topic`，空列表报 `INVALID_TOPICS`。

### 4.2 总线

```python
broker = RealtimeBroker(max_queue_size=256, error_handler=None)
async with broker.subscribe("orders") as subscription:
    await broker.publish("orders", {"id": "O1"}, event="created")
    async for event in subscription:
        ...
```

- `publish` 返回成功入队的订阅数；只匹配精确主题。
- 队列满时清空该订阅队列、终止订阅并上报 `SLOW_CONSUMER`；不静默丢事件、不阻塞所有发布者。
- `error_handler(event: dict) -> Any` 可同步或异步；未配置时写 `logging` 错误日志；处理器自身异常只记录，不替代原始发布结果。
- `close()` 关闭全部订阅并清空主题表；上下文退出自动退订。

### 4.3 SSE

```python
endpoint = create_sse_endpoint(
    broker,
    authorize=authorize,
    heartbeat_interval=15.0,
    retry_ms=3000,
)
app.add_route("/events", endpoint, methods=["GET"])
```

- 响应：`text/event-stream; charset=utf-8`、`Cache-Control: no-cache`、`X-Accel-Buffering: no`。
- 建流先发送 `: connected\n\n`；心跳为 `: ping\n\n`。
- 数据帧：`event:`、可选 `id:`、`data:`；JSON 使用 UTF-8、紧凑分隔符。
- 未授权：返回 JSON HTTP `403`；主题解析失败：返回 JSON HTTP `400`；错误体为 `{"detail":{"code":...,"message":...}}`。
- 流中错误：发送 `event: error`，数据仅含 `code` 与 `message`；致命订阅/内部错误随后结束，`REPLAY_UNSUPPORTED` 仅提示并继续；不把正常事件字段当错误。
- 收到 `Last-Event-ID`：发送一次 `REPLAY_UNSUPPORTED` 错误帧后继续接收新事件；不声称已补发，也不主动结束导致重连循环。

### 4.4 WebSocket

```python
endpoint = create_websocket_endpoint(broker, authorize=authorize, heartbeat_interval=15.0)
app.add_websocket_route("/ws", endpoint)
```

- 连接成功后先发 `{"type":"ready","topics":[...]}`。
- 事件帧：`{"type":"event","topic":...,"event":...,"data":...}`，有 `event_id` 时才加 `id`。
- 错误帧：`{"type":"error","error":{"code":...,"message":...}}`，随后以 `1008` 关闭。
- 服务端每 `heartbeat_interval` 秒发 `{"type":"ping"}`；客户端可回 `{"type":"pong"}`。
- 其他客户端消息、非法 JSON、二进制消息均回 `UNSUPPORTED_CLIENT_MESSAGE` 错误帧并关闭；不静默忽略。
- 断连、发送异常、任务取消均退订并清理后台任务。

### 4.5 安装门面

```python
install_realtime(
    app,
    broker,
    authorize=authorize,
    sse_path="/-/realtime/sse",
    websocket_path="/-/realtime/ws",
)
```

内部使用 `app.add_route` 与 WebSocket 路由兼容入口（优先 `app.add_websocket_route`，否则 `app.router.add_websocket_route`），不导入 FastAPI，因此 Starlette/FastAPI 均可挂载。

## 5. 执行步骤（逐步骤状态，可中断续做）

**执行期间主文档只读：状态记录于 `tmp/execution-status-PyStore实时通信公共库.md`；下表 `[x]` 由收尾一次性勾选。**

| 步骤 | 状态 | 详细说明 |
|---|---|---|
| 1. 包骨架与总线 | [x] 已完成 | 新建 `realtime/pyproject.toml`、`__init__.py`、`bus.py`；验证 `asyncio` 发布订阅、退订、溢出与关闭 |
| 2. SSE 传输 | [x] 已完成 | 新建 `sse.py`；验证帧格式、鉴权、查询主题、心跳与 `Last-Event-ID` |
| 3. WebSocket 传输 | [x] 已完成 | 新建 `websocket.py`、`asgi.py`；用 TestClient 验证 ready/event/pong/错误/鉴权 |
| 4. 文档与全量验证 | [x] 已完成 | 写 README 安装与边界；运行 ruff、mypy、pytest、构建检查；归档执行文档 |

## 6. 实施顺序（阶段依赖）

总线 → SSE / WebSocket（共用总线）→ 安装门面与验证。

## 7. 禁止事项

- 禁止修改现有 `storepy` 核心依赖或把 FastAPI/Starlette 写入其运行依赖。
- 禁止默认允许匿名主题；禁止通配符隐式订阅。
- 禁止把“未实现跨进程/回放”描述成已支持，禁止静默丢弃慢消费者或非法客户端消息。
- 禁止自动把任意 CRUD 返回值广播给所有连接；事件必须由业务显式发布。
- 禁止声称已完成真实多实例、Redis Pub/Sub 或浏览器 E2E 验证（本轮不包含）。

## 8. 注意事项

1. Python >= 3.10；并发原语使用 `asyncio`，不引入第三方核心依赖。
2. SSE/WebSocket extras 均允许使用 Starlette；测试额外使用 `httpx`。
3. 包名 `storepy-realtime` 已于 2026-12-10 通过 PyPI JSON API 核实未被占用；尚未发布。
4. 不自动提交、不推送、不发布到 PyPI，除非用户另行明确要求；步骤存档仅在用户既有项目规则明确要求时执行。

## 9. 实际验证记录（2026-12-10）

- Python 3.10.20 + Starlette 0.37.2 + FastAPI 0.115.0 + httpx 0.27.2：`29 passed`；ruff、mypy 通过。
- Python 3.12.13 + Starlette 1.10.0 + FastAPI 0.166.0 + httpx 0.27.2：`29 passed`；ruff、mypy 通过。
- 现有核心抽查：`.venv-312` 运行 `tests/test_py_store.py tests/test_metadef.py`，`55 passed`；`pyproject.toml` 与 `src/py_store` 无改动。
- `uv build` 成功生成 wheel 与 sdist；隔离 Python 3.10 直接导入 wheel，确认未加载 `starlette`。
- 未执行：真实浏览器 EventSource/WebSocket E2E、真实 Uvicorn 多 worker、多实例消息广播、Redis Pub/Sub、PyPI 发布。
