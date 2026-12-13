"""Starlette/FastAPI 的 Server-Sent Events 端点。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import StreamingResponse

from .bus import (
    RealtimeBroker,
    RealtimeError,
    RealtimeEvent,
    Subscription,
    TopicError,
    authorize_topics,
    maybe_await,
    normalize_topics,
)

__all__ = ["create_sse_endpoint", "format_sse"]

logger = logging.getLogger("storepy_realtime.sse")
Authorizer = Callable[[Any, str], Any]
TopicResolver = Callable[[Any], Any]


def _json(data: Any) -> str:
    """输出单行、严格 JSON，避免 SSE data 行被序列化内容拆断。"""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def format_sse(event: RealtimeEvent) -> str:
    """把正常事件格式化为 SSE 帧；字段已在 RealtimeEvent 中禁止 CR/LF/NUL。"""
    lines = [f"event: {event.event}", f"data: {_json(event.data)}"]
    if event.event_id is not None:
        lines.insert(1, f"id: {event.event_id}")
    return "\n".join(lines) + "\n\n"


def _error_frame(error: RealtimeError) -> str:
    """错误事件专用帧：event 固定为 error，data 为 code/message 对象。"""
    return f"event: error\ndata: {_json(error.as_dict())}\n\n"


def _default_topics(request: Request) -> list[str]:
    """从重复查询参数 ``topic`` 读取主题，例如 ``?topic=orders&topic=users``。"""
    return request.query_params.getlist("topic")


def _error_response(status_code: int, error: RealtimeError) -> Any:
    """构造统一 JSON 错误响应；直接返回以兼容 Starlette 0.37-1.x。"""
    from starlette.responses import JSONResponse

    return JSONResponse(status_code=status_code, content={"detail": error.as_dict()})


def create_sse_endpoint(
    broker: RealtimeBroker,
    *,
    authorize: Authorizer | None = None,
    resolve_topics: TopicResolver | None = None,
    heartbeat_interval: float = 15.0,
    retry_ms: int | None = 3000,
) -> Callable[[Request], Any]:
    """创建可直接用于 ``app.add_route`` 的 SSE 端点。

    浏览器 EventSource 无法自定义 Authorization 头，宿主可在 ``authorize`` 中读取
    Cookie/会话，或通过 ``resolve_topics`` 解析自定义连接信息。
    """
    if not isinstance(broker, RealtimeBroker):
        raise TypeError("broker 必须是 RealtimeBroker")
    if isinstance(heartbeat_interval, bool) or not isinstance(
        heartbeat_interval, (int, float)
    ) or heartbeat_interval <= 0:
        raise ValueError("heartbeat_interval 必须是正数（秒）")
    if retry_ms is not None and (
        isinstance(retry_ms, bool) or not isinstance(retry_ms, int) or retry_ms < 0
    ):
        raise ValueError("retry_ms 必须是非负整数或 None")
    resolver = resolve_topics or _default_topics

    async def endpoint(request: Request) -> Any:
        """建流前完成主题解析与鉴权；不合法请求不会创建订阅。"""
        try:
            raw_topics = await maybe_await(resolver(request))
            topics = normalize_topics(raw_topics, max_topics=broker.max_topics)
            await authorize_topics(authorize, request, topics)
        except TopicError as exc:
            logger.warning("SSE 主题校验拦截：layer=realtime.sse code=%s reason=%s", exc.code, exc)
            return _error_response(400, exc)
        except RealtimeError as exc:
            status = 403 if exc.code in {"FORBIDDEN", "AUTH_FORBIDDEN"} else 500
            logger.warning("SSE 订阅拦截：layer=realtime.sse code=%s reason=%s", exc.code, exc)
            return _error_response(status, exc)
        except Exception:
            logger.exception("SSE 主题解析失败")
            error = RealtimeError("主题解析失败", code="TOPIC_RESOLUTION_FAILED")
            return _error_response(500, error)

        replay_warning = None
        if request.headers.get("last-event-id"):
            logger.warning(
                "SSE 回放降级：layer=realtime.sse code=REPLAY_UNSUPPORTED "
                "reason=未配置历史存储；继续推送新事件，客户端需按业务查询补齐断线期间数据"
            )
            replay_warning = _error_frame(
                RealtimeError(
                    "本实现不保存事件历史，无法按 Last-Event-ID 补发；将继续推送新事件",
                    code="REPLAY_UNSUPPORTED",
                )
            )

        async def stream() -> AsyncIterator[str]:
            """订阅生命周期与响应生成器绑定；任何退出路径都退订。"""
            subscription: Subscription | None = None
            event_task: asyncio.Task[Any] | None = None
            try:
                active_subscription = broker.subscribe(*topics)
                subscription = active_subscription
                yield ": connected\n\n"
                if retry_ms is not None:
                    yield f"retry: {retry_ms}\n\n"
                if replay_warning is not None:
                    # 只警告一次并继续实时流；结束响应会导致浏览器携带同一 Last-Event-ID 重连。
                    yield replay_warning
                event_task = asyncio.create_task(active_subscription.__anext__())
                while True:
                    # 断连由 StreamingResponse 的 listen_for_disconnect 取消生成器；
                    # 此处不能先 await request.is_disconnected()，否则会阻塞事件读取。
                    done, _pending = await asyncio.wait(
                        {event_task}, timeout=float(heartbeat_interval)
                    )
                    if not done:
                        # 保留事件任务，心跳不取消订阅读取。
                        yield ": ping\n\n"
                        continue
                    try:
                        event = event_task.result()
                    except StopAsyncIteration:
                        event_task = None
                        break
                    except RealtimeError as exc:
                        event_task = None
                        logger.warning(
                            "SSE 流终止：layer=realtime.sse code=%s reason=%s", exc.code, exc
                        )
                        yield _error_frame(exc)
                        break
                    event_task = None
                    yield format_sse(event)
                    event_task = asyncio.create_task(active_subscription.__anext__())
            except asyncio.CancelledError:
                raise
            except RealtimeError as exc:
                logger.warning("SSE 订阅创建或流处理失败：code=%s reason=%s", exc.code, exc)
                yield _error_frame(exc)
            except Exception:
                logger.exception("SSE 流异常终止：topics=%s", ",".join(topics))
                yield _error_frame(
                    RealtimeError("事件流内部错误", code="STREAM_INTERNAL_ERROR")
                )
            finally:
                if event_task is not None:
                    if not event_task.done():
                        event_task.cancel()
                    try:
                        await event_task
                    except (asyncio.CancelledError, StopAsyncIteration, RealtimeError):
                        pass
                    except Exception:
                        logger.debug("SSE 事件任务清理异常", exc_info=True)
                if subscription is not None:
                    await subscription.close()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return endpoint
