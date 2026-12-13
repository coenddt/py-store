"""Starlette/FastAPI 的 WebSocket 主题订阅端点。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from .bus import (
    RealtimeBroker,
    RealtimeError,
    Subscription,
    authorize_topics,
    maybe_await,
    normalize_topics,
)

__all__ = ["create_websocket_endpoint"]

logger = logging.getLogger("storepy_realtime.websocket")
Authorizer = Callable[[Any, str], Any]
TopicResolver = Callable[[Any], Any]


def _default_topics(websocket: WebSocket) -> list[str]:
    """从重复查询参数 ``topic`` 读取主题。"""
    return websocket.query_params.getlist("topic")


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """取消并等待辅助任务；已完成任务只取回异常，避免未观察告警。"""
    if task is None:
        return
    if task.done():
        if not task.cancelled():
            task.exception()
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("WebSocket 辅助任务清理时异常", exc_info=True)


async def _send_error(websocket: WebSocket, error: RealtimeError, code: int = 1008) -> None:
    """尽力发送错误帧并关闭；连接已断开时仅记录调试日志。"""
    try:
        await websocket.send_json({"type": "error", "error": error.as_dict()})
        await websocket.close(code=code)
    except (WebSocketDisconnect, RuntimeError):
        logger.debug("WebSocket 已断开，错误帧无法送达：%s", error.code)


def create_websocket_endpoint(
    broker: RealtimeBroker,
    *,
    authorize: Authorizer | None = None,
    resolve_topics: TopicResolver | None = None,
    heartbeat_interval: float = 15.0,
) -> Callable[[WebSocket], Any]:
    """创建可直接用于 ``app.add_websocket_route`` 的端点。"""
    if not isinstance(broker, RealtimeBroker):
        raise TypeError("broker 必须是 RealtimeBroker")
    if isinstance(heartbeat_interval, bool) or not isinstance(
        heartbeat_interval, (int, float)
    ) or heartbeat_interval <= 0:
        raise ValueError("heartbeat_interval 必须是正数（秒）")
    resolver = resolve_topics or _default_topics

    async def endpoint(websocket: WebSocket) -> None:
        """连接、鉴权、事件转发、心跳与清理的完整生命周期。"""
        await websocket.accept()
        subscription: Subscription | None = None
        receiver_task: asyncio.Task[Any] | None = None
        event_task: asyncio.Task[Any] | None = None
        try:
            raw_topics = await maybe_await(resolver(websocket))
            topics = normalize_topics(raw_topics, max_topics=broker.max_topics)
            await authorize_topics(authorize, websocket, topics)
            await websocket.send_json({"type": "ready", "topics": list(topics)})
            subscription = broker.subscribe(*topics)
            receiver_task = asyncio.create_task(websocket.receive())
            event_task = asyncio.create_task(subscription.__anext__())

            while True:
                done, _pending = await asyncio.wait(
                    {event_task, receiver_task},
                    timeout=float(heartbeat_interval),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # 事件任务继续保留；心跳不能取消已经在等待的订阅读取。
                    await websocket.send_json({"type": "ping"})
                    continue

                # 控制消息先处理；若事件同时完成，下一轮立即发送，不取消事件任务。
                if receiver_task in done:
                    message = receiver_task.result()
                    if message.get("type") == "websocket.disconnect":
                        raise WebSocketDisconnect(message.get("code", 1000))
                    text = message.get("text")
                    if message.get("bytes") is not None:
                        raise RealtimeError(
                            "不支持二进制客户端消息", code="UNSUPPORTED_CLIENT_MESSAGE"
                        )
                    try:
                        payload = json.loads(text) if isinstance(text, str) else None
                    except (TypeError, ValueError) as exc:
                        raise RealtimeError(
                            "客户端消息必须是合法 JSON 文本",
                            code="UNSUPPORTED_CLIENT_MESSAGE",
                        ) from exc
                    if not isinstance(payload, dict) or payload.get("type") != "pong":
                        raise RealtimeError(
                            "仅支持 {\"type\":\"pong\"} 客户端控制消息",
                            code="UNSUPPORTED_CLIENT_MESSAGE",
                        )
                    receiver_task = asyncio.create_task(websocket.receive())

                if event_task in done:
                    event = event_task.result()
                    event_task = None
                    await websocket.send_json(event.to_dict())
                    event_task = asyncio.create_task(subscription.__anext__())
        except WebSocketDisconnect:
            pass
        except RealtimeError as exc:
            logger.warning(
                "WebSocket 订阅或消息拦截：layer=realtime.websocket code=%s reason=%s",
                exc.code,
                exc,
            )
            await _send_error(websocket, exc)
        except StopAsyncIteration:
            await websocket.close(code=1012)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("WebSocket 流内部错误")
            await _send_error(
                websocket,
                RealtimeError("事件流内部错误", code="STREAM_INTERNAL_ERROR"),
                code=1011,
            )
        finally:
            await _cancel_task(event_task)
            await _cancel_task(receiver_task)
            if subscription is not None:
                await subscription.close()

    return endpoint
