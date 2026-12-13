# storepy-realtime

`storepy` 生态的实时通信公共库：进程内主题总线 + SSE + WebSocket，适用于 Starlette / FastAPI。

- **核心零第三方运行时依赖**：`RealtimeBroker` 可单独用于 asyncio 任务。
- **传输层按需导入**：`storepy_realtime.sse` 与 `storepy_realtime.websocket` 使用 Starlette。
- **默认拒绝**：必须注入 `authorize`，且逐主题严格返回 `True` 才放行。
- **有界队列**：慢消费者会被终止并收到 `SLOW_CONSUMER`，不会无限缓冲或静默丢事件。
- **生命周期清理**：断连、取消、总线关闭都会退订。

> **发布状态：0.1.0 尚未发布到 PyPI。** 当前从本仓库源码安装；下面的 PyPI 安装命令在发布后才可用。

## 安装

发布后：

```bash
# 只用进程内总线
pip install storepy-realtime

# SSE（包含 ASGI 挂载门面）
pip install "storepy-realtime[sse]"

# WebSocket
pip install "storepy-realtime[websocket]"
```

当前仓库本地安装（在 `py-store/` 目录执行）：

```powershell
python -m pip install -e "./realtime[sse,websocket]"
```

要求 Python >= 3.10。已在 Python 3.10 + Starlette 0.37 / FastAPI 0.115 与 Python 3.12 + Starlette 1.x / FastAPI 0.166 环境验证。

## 快速开始

```python
from fastapi import FastAPI
from storepy_realtime import RealtimeBroker
from storepy_realtime.asgi import install_realtime

app = FastAPI()
broker = RealtimeBroker(max_queue_size=256)


async def authorize(connection, topic: str) -> bool:
    # connection 是 Request（SSE）或 WebSocket。
    # 前置认证中间件应已验证会话并写入 connection.state.user。
    user = getattr(connection.state, "user", None)
    return bool(user and topic in user["allowedTopics"])


install_realtime(
    app,
    broker,
    authorize=authorize,
    sse_path="/-/realtime/sse",
    websocket_path="/-/realtime/ws",
)
```

客户端通过重复查询参数选择主题：

```text
/-/realtime/sse?topic=orders&topic=users
/-/realtime/ws?topic=orders&topic=users
```

也可以分别使用 `create_sse_endpoint` / `create_websocket_endpoint` 挂载到现有路由。`resolve_topics` 可改为从已认证会话或路径参数解析主题；返回字符串或主题可迭代对象，支持同步/异步函数。

## 发布业务事件

```python
doc = await store.insert("Order", {"title": "示例订单"})

# 仅在数据成功提交后发布；事务中应在 commit 后发布。
await broker.publish(
    f"orders.{doc['_id']}",
    {"_id": doc["_id"], "status": doc["status"]},
    event="created",
    event_id="order-created:" + doc["_id"],
)
```

主题规则：1–128 位，以字母或数字开头，后续允许字母、数字、`.`、`_`、`:`、`-`；默认每连接最多 16 个不同主题。只支持精确匹配，不支持通配符。

**不要把 CRUD 返回值未经字段裁剪就广播。** 主题授权不能替代字段级权限；发布前应确保事件中的每个字段都允许该主题的订阅者读取。

### 直接使用总线

```python
import asyncio
from storepy_realtime import RealtimeBroker

broker = RealtimeBroker()

async def worker() -> None:
    async with broker.subscribe("orders") as subscription:
        async for event in subscription:
            print(event.topic, event.event, event.data)

task = asyncio.create_task(worker())
await broker.publish("orders", {"id": "O1"}, event="created")
await broker.close()
await task
```

`publish` 返回成功进入订阅队列的数量，不代表网络发送或客户端已确认。

## 协议

### SSE

响应头为 `text/event-stream; charset=utf-8`、`Cache-Control: no-cache`、`X-Accel-Buffering: no`。连接后发送 `: connected`，默认每 15 秒发送 `: ping` 注释帧。

```text
event: created
id: order-created:O1
data: {"_id":"O1","status":"paid"}

```

错误帧：

```text
event: error
data: {"code":"REPLAY_UNSUPPORTED","message":"..."}

```

浏览器示例：

```javascript
const events = new EventSource("/-/realtime/sse?topic=orders");
events.addEventListener("created", (message) => {
  const data = JSON.parse(message.data);
  console.log(data);
});
events.addEventListener("error", (message) => {
  // 网络重连错误可能没有 message.data；服务端错误帧才有 code/message。
  if (message.data) console.error(JSON.parse(message.data).code);
});
```

SSE 建流前的主题错误以 JSON HTTP 响应返回：参数错误 `400`，无权限 `403`。已开始的流内错误使用 `event: error`。

**不支持 `Last-Event-ID` 补发。** 携带该请求头时会先收到一次 `REPLAY_UNSUPPORTED` 错误帧，随后继续接收新事件；不会伪造历史补发，也不会主动结束连接造成重连循环。`retry_ms` 只控制浏览器重连等待时间，不是历史回放。

### WebSocket

连接并通过鉴权后：

```json
{"type":"ready","topics":["orders"]}
```

服务端事件：

```json
{
  "type": "event",
  "topic": "orders",
  "event": "created",
  "data": {"id": "O1"},
  "id": "order-created:O1"
}
```

其中心跳为 `{"type":"ping"}`，客户端回复 `{"type":"pong"}`。客户端不得发送业务消息；二进制、非法 JSON 和非 `pong` 文本都会收到 `UNSUPPORTED_CLIENT_MESSAGE` 错误帧，随后以 `1008` 关闭。

错误帧：

```json
{"type":"error","error":{"code":"FORBIDDEN","message":"无权订阅主题 secret"}}
```

## 错误码

| code | 含义 |
|---|---|
| `INVALID_TOPICS` / `INVALID_TOPIC` | 主题列表为空、超量或含非法字符 |
| `AUTH_FORBIDDEN` | 未注入鉴权回调，默认拒绝 |
| `FORBIDDEN` | 某主题未被显式允许 |
| `AUTHORIZATION_FAILED` | 鉴权回调异常；内部异常只记录日志，不发给客户端 |
| `SLOW_CONSUMER` | 订阅队列已满，连接被终止 |
| `REPLAY_UNSUPPORTED` | 请求了 `Last-Event-ID`，但本实现无历史可补发 |
| `UNSUPPORTED_CLIENT_MESSAGE` | WebSocket 客户端消息不受支持 |
| `BROKER_CLOSED` | 总线已关闭后继续发布 |
| `STREAM_INTERNAL_ERROR` | 传输层内部错误，详情见服务端日志 |

可通过 `RealtimeBroker(error_handler=...)` 接管慢消费者等运行时反馈；处理器可为同步或异步函数，异常不会改变原始发布结果。

## 当前边界（0.1.0）

1. **仅单进程、单事件循环。** 每个 Uvicorn worker / 实例都有独立总线；在 A 实例发布不会自动到达 B 实例的连接。多实例需要后续增加 Redis Pub/Sub、PostgreSQL `NOTIFY` 等跨进程 fanout。
2. **不持久化、不保存历史、不提供断线补发。** 断线期间的事件不会在重连后自动恢复，业务需要按 `id`/`updatedAt` 重新查询补齐。
3. **不自动监听数据库变更。** 当前不挂钩 `store.insert/update/remove/mutation`，由业务在写成功后显式 `publish`；也不监听 MongoDB Change Data Capture。
4. **不是消息队列。** 没有消费确认、重试、死信、顺序保证跨进程或 exactly-once 语义。
5. **不替代认证与来源校验。** 宿主必须完成会话认证、Cookie/CSRF 与 WebSocket Origin 校验，并保证事件数据已做字段级授权。
