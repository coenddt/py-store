"""进程内主题事件总线。

只提供当前事件循环、当前进程内的尽力送达：不持久化、不回放、不跨进程。
队列满时终止慢订阅并上报 ``SLOW_CONSUMER``，绝不静默丢弃事件。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "RealtimeBroker",
    "RealtimeError",
    "RealtimeEvent",
    "Subscription",
    "TopicError",
    "normalize_topics",
    "validate_topic",
]

_TOPIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_RESERVED_CONTROL_RE = re.compile(r"[\x00\r\n]")
logger = logging.getLogger("storepy_realtime")


class RealtimeError(Exception):
    """实时通信可预期错误；``code`` 是稳定的机器可读错误码。"""

    code = "REALTIME_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code

    def as_dict(self) -> dict[str, str]:
        """返回不含堆栈的错误载荷，供 SSE/WebSocket 帧直接使用。"""
        return {"code": self.code, "message": str(self)}


class TopicError(RealtimeError):
    """主题或连接主题列表不合法。"""

    code = "INVALID_TOPICS"


class SubscriptionError(RealtimeError):
    """订阅被异常终止（例如慢消费者或总线关闭）。"""

    code = "SUBSCRIPTION_CLOSED"


def validate_topic(topic: Any) -> str:
    """校验单个主题并返回原字符串；非法值显式抛 ``INVALID_TOPIC``。"""
    if not isinstance(topic, str) or not _TOPIC_RE.fullmatch(topic):
        raise TopicError(
            "主题须为 1-128 位，以字母或数字开头，仅允许字母、数字、. _ : -",
            code="INVALID_TOPIC",
        )
    return topic


def _validate_frame_text(value: Any, field: str) -> str:
    """校验 SSE 字段不能包含换行或 NUL，防止事件帧注入。"""
    if not isinstance(value, str) or not value or _RESERVED_CONTROL_RE.search(value):
        raise RealtimeError(
            f"{field} 须为非空字符串，且不能包含 CR/LF/NUL",
            code="INVALID_EVENT_FIELD",
        )
    return value


def normalize_topics(
    topics: str | Iterable[str], *, max_topics: int = 16
) -> tuple[str, ...]:
    """归一化主题集合：去重、保序、拒绝空列表、超量和非法主题。"""
    if isinstance(topics, str):
        raw: Iterable[Any] = [topics]
    else:
        if topics is None or isinstance(topics, (bytes, bytearray)):
            raise TopicError("至少需要一个有效主题")
        raw = topics
    try:
        candidates = list(raw)
    except TypeError as exc:
        raise TopicError("topics 须为主题字符串或可迭代对象") from exc
    if not candidates:
        raise TopicError("至少需要一个有效主题")
    normalized: list[str] = []
    seen: set[str] = set()
    for topic in candidates:
        valid = validate_topic(topic)
        if valid not in seen:
            normalized.append(valid)
            seen.add(valid)
    if len(normalized) > max_topics:
        raise TopicError(f"单个连接最多订阅 {max_topics} 个不同主题")
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class RealtimeEvent:
    """一条已校验的主题事件。"""

    topic: str
    data: Any
    event: str = "message"
    event_id: str | None = None

    def __post_init__(self) -> None:
        validate_topic(self.topic)
        _validate_frame_text(self.event, "event")
        if self.event_id is not None:
            _validate_frame_text(self.event_id, "event_id")
        try:
            encoded = json.dumps(
                self.data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as exc:
            raise RealtimeError(
                "事件 data 必须是可严格 JSON 序列化的值（NaN/Infinity 也不支持）",
                code="INVALID_EVENT_DATA",
            ) from exc
        # 生成与调用方对象分离的快照，防止发布后外部修改队列中的事件。
        object.__setattr__(self, "data", json.loads(encoded))

    def to_dict(self) -> dict[str, Any]:
        """转换为 WebSocket 事件帧（无 event_id 时不输出 id 字段）。"""
        frame: dict[str, Any] = {
            "type": "event",
            "topic": self.topic,
            "event": self.event,
            "data": self.data,
        }
        if self.event_id is not None:
            frame["id"] = self.event_id
        return frame


_END = object()


class Subscription:
    """单个主题集合的有界订阅；由 :class:`RealtimeBroker` 创建。"""

    def __init__(
        self,
        broker: RealtimeBroker,
        topics: tuple[str, ...],
        max_queue_size: int,
    ) -> None:
        self._broker = broker
        self.topics = frozenset(topics)
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max_queue_size)
        self._closed = False
        self._failure: SubscriptionError | None = None
        self._terminal_seen = False

    @property
    def closed(self) -> bool:
        """是否已经退订或被终止。"""
        return self._closed

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> RealtimeEvent:
        """取下一事件；正常关闭结束迭代，异常终止抛出对应错误。"""
        if self._terminal_seen:
            if self._failure is not None:
                raise self._failure
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _END:
            self._terminal_seen = True
            if self._failure is not None:
                raise self._failure
            raise StopAsyncIteration
        return item

    def _offer(self, event: RealtimeEvent) -> None:
        """非阻塞入队；满队列立即终止订阅并要求 broker 告警。"""
        if self._closed:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull as exc:
            error = SubscriptionError(
                f"主题 {event.topic} 的订阅队列已满（{self._queue.maxsize}），连接已终止",
                code="SLOW_CONSUMER",
            )
            self._terminate(error)
            self._broker._report_overflow(self, event.topic, self._queue.maxsize, exc)

    def _terminate(self, error: SubscriptionError | None = None) -> None:
        """清空积压并放入终止哨兵；重复调用幂等。"""
        if self._closed:
            return
        self._closed = True
        self._failure = error
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self._queue.put_nowait(_END)
        except asyncio.QueueFull:  # pragma: no cover - 刚清空，理论上不会发生
            pass
        self._broker._remove(self)

    async def close(self) -> None:
        """正常关闭并从 broker 退订；幂等。"""
        self._terminate(None)


ErrorHandler = Callable[[dict[str, Any]], Any]


class RealtimeBroker:
    """进程内精确主题事件总线。"""

    def __init__(
        self,
        *,
        max_queue_size: int = 256,
        max_topics: int = 16,
        error_handler: ErrorHandler | None = None,
    ) -> None:
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int):
            raise TypeError("max_queue_size 必须是正整数")
        if max_queue_size <= 0:
            raise ValueError("max_queue_size 必须是正整数")
        if isinstance(max_topics, bool) or not isinstance(max_topics, int) or max_topics <= 0:
            raise ValueError("max_topics 必须是正整数")
        if error_handler is not None and not callable(error_handler):
            raise TypeError("error_handler 必须可调用或为 None")
        self.max_queue_size = max_queue_size
        self.max_topics = max_topics
        self._error_handler = error_handler
        self._subscriptions: set[Subscription] = set()
        self._closed = False

    @property
    def closed(self) -> bool:
        """总线是否已关闭。"""
        return self._closed

    @property
    def subscription_count(self) -> int:
        """当前活跃订阅数（一个连接对应一个 Subscription）。"""
        return len(self._subscriptions)

    def subscribe(self, *topics: str) -> Subscription:
        """创建并注册订阅；可使用 ``async with`` 自动退订。"""
        if self._closed:
            raise RealtimeError("实时事件总线已关闭", code="BROKER_CLOSED")
        normalized = normalize_topics(topics, max_topics=self.max_topics)
        subscription = Subscription(self, normalized, self.max_queue_size)
        self._subscriptions.add(subscription)
        return subscription

    async def unsubscribe(self, subscription: Subscription) -> None:
        """退订指定订阅；非本总线创建的订阅显式报错。"""
        if not isinstance(subscription, Subscription) or subscription._broker is not self:
            raise TypeError("subscription 必须由当前 RealtimeBroker 创建")
        await subscription.close()

    async def publish(
        self,
        topic: str,
        data: Any,
        *,
        event: str = "message",
        event_id: str | None = None,
    ) -> int:
        """发布事件到精确匹配主题，返回成功入队的订阅数。"""
        return await self.publish_event(
            RealtimeEvent(topic=topic, data=data, event=event, event_id=event_id)
        )

    async def publish_event(self, event: RealtimeEvent) -> int:
        """发布已构造事件；总线关闭后显式报错。"""
        if self._closed:
            raise RealtimeError("实时事件总线已关闭", code="BROKER_CLOSED")
        if not isinstance(event, RealtimeEvent):
            raise TypeError("event 必须是 RealtimeEvent")
        delivered = 0
        for subscription in tuple(self._subscriptions):
            if event.topic not in subscription.topics or subscription.closed:
                continue
            before_closed = subscription.closed
            subscription._offer(event)
            if not before_closed and not subscription.closed:
                delivered += 1
        return delivered

    def _remove(self, subscription: Subscription) -> None:
        """从活跃集合移除；由 Subscription 关闭路径调用。"""
        self._subscriptions.discard(subscription)

    def _report_overflow(
        self,
        subscription: Subscription,
        topic: str,
        size: int,
        cause: asyncio.QueueFull,
    ) -> None:
        """同步上报溢出；异步 handler 交给当前事件循环执行并观察异常。"""
        payload = {
            "type": "realtime_subscription_overflow",
            "code": "SLOW_CONSUMER",
            "layer": "realtime",
            "topic": topic,
            "queueSize": size,
            "message": "订阅队列已满，慢消费者连接已终止",
            "hint": "提高消费速度或调大 max_queue_size；本实现不做无限缓冲与历史补发",
        }
        handler = self._error_handler
        if handler is None:
            logger.error("%s", payload)
            return
        try:
            result = handler(payload)
        except Exception:
            logger.exception("realtime error_handler 同步执行失败")
            return
        if inspect.isawaitable(result):
            task = asyncio.create_task(self._ignore_handler_errors(result))
            task.add_done_callback(_consume_task_exception)

    @staticmethod
    async def _ignore_handler_errors(awaitable: Awaitable[Any]) -> None:
        """等待异步反馈处理器；其异常只记录，不影响事件发布主路径。"""
        try:
            await awaitable
        except Exception:
            logger.exception("realtime error_handler 异步执行失败")

    async def close(self) -> None:
        """关闭全部订阅并清空注册表；幂等。"""
        if self._closed:
            return
        self._closed = True
        for subscription in tuple(self._subscriptions):
            subscription._terminate(None)
        self._subscriptions.clear()


def _consume_task_exception(task: asyncio.Task[None]) -> None:
    """取回后台任务异常，避免 asyncio 输出未观察异常。"""
    if not task.cancelled():
        task.exception()


async def maybe_await(value: Any) -> Any:
    """等待可等待对象，普通值原样返回（供同步/异步鉴权共用）。"""
    if inspect.isawaitable(value):
        return await value
    return value


async def authorize_topics(
    authorize: Callable[[Any, str], Any] | None,
    connection: Any,
    topics: Iterable[str],
) -> None:
    """逐主题鉴权；只有严格返回 ``True`` 才放行。

    ``None`` 表示使用显式拒绝所有主题的默认策略，避免忘记注入鉴权时意外公开数据。
    鉴权异常转换为 ``AUTHORIZATION_FAILED``，不将内部异常文本发送给客户端。
    """
    if authorize is None:
        logger.error("realtime 未配置 authorize，已按默认拒绝策略拦截所有主题")
        raise RealtimeError("必须注入 authorize 回调；默认拒绝所有主题", code="AUTH_FORBIDDEN")
    for topic in topics:
        try:
            allowed = await maybe_await(authorize(connection, topic))
        except RealtimeError:
            raise
        except Exception as exc:
            logger.exception("realtime authorize 执行失败：topic=%s", topic)
            raise RealtimeError("主题鉴权执行失败", code="AUTHORIZATION_FAILED") from exc
        if allowed is not True:
            raise RealtimeError(f"无权订阅主题 {topic}", code="FORBIDDEN")
