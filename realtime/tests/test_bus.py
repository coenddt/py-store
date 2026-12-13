from __future__ import annotations

import asyncio

import pytest

from storepy_realtime import (
    RealtimeBroker,
    RealtimeError,
    RealtimeEvent,
    TopicError,
    normalize_topics,
)


async def test_publish_only_exact_topic_and_unsubscribe() -> None:
    broker = RealtimeBroker()
    first = broker.subscribe("orders", "users")
    second = broker.subscribe("orders.created")

    assert await broker.publish("orders", {"id": 1}, event="created") == 1
    event = await asyncio.wait_for(first.__anext__(), timeout=1)
    assert event.topic == "orders"
    assert event.data == {"id": 1}
    assert second._queue.empty()

    await first.close()
    assert await broker.publish("orders", {"id": 2}) == 0
    assert broker.subscription_count == 1
    await broker.close()


async def test_async_context_manager_closes_subscription() -> None:
    broker = RealtimeBroker()
    async with broker.subscribe("orders") as subscription:
        assert broker.subscription_count == 1
    assert subscription.closed
    assert broker.subscription_count == 0
    await broker.close()


async def test_close_ends_async_iteration_and_is_idempotent() -> None:
    broker = RealtimeBroker()
    subscription = broker.subscribe("orders")
    await broker.close()
    await broker.close()
    with pytest.raises(StopAsyncIteration):
        await subscription.__anext__()
    with pytest.raises(RealtimeError) as exc_info:
        await broker.publish("orders", {"id": 1})
    assert exc_info.value.code == "BROKER_CLOSED"


async def test_slow_consumer_is_terminated_and_reported() -> None:
    reports: list[dict] = []
    broker = RealtimeBroker(max_queue_size=1, error_handler=reports.append)
    subscription = broker.subscribe("orders")

    assert await broker.publish("orders", {"n": 1}) == 1
    assert await broker.publish("orders", {"n": 2}) == 0
    assert subscription.closed
    assert reports[0]["code"] == "SLOW_CONSUMER"
    assert reports[0]["queueSize"] == 1
    with pytest.raises(RealtimeError) as exc_info:
        await subscription.__anext__()
    assert exc_info.value.code == "SLOW_CONSUMER"
    assert broker.subscription_count == 0
    await broker.close()


async def test_async_error_handler_failure_does_not_change_publish_result() -> None:
    async def broken_handler(_event: dict) -> None:
        raise RuntimeError("sink down")

    broker = RealtimeBroker(max_queue_size=1, error_handler=broken_handler)
    broker.subscribe("orders")
    await broker.publish("orders", {"n": 1})
    assert await broker.publish("orders", {"n": 2}) == 0
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await broker.close()


@pytest.mark.parametrize(
    "topics",
    [[], [""], ["bad topic"], ["a" * 129], [b"bytes"], [f"t{i}" for i in range(17)]],
)
def test_invalid_topics_are_rejected(topics: list) -> None:
    with pytest.raises(TopicError):
        normalize_topics(topics)


def test_topic_dedup_and_event_validation() -> None:
    assert normalize_topics(["orders", "orders", " users "][:2]) == ("orders",)
    with pytest.raises(RealtimeError) as exc_info:
        RealtimeEvent(topic="orders", data={"value": float("nan")})
    assert exc_info.value.code == "INVALID_EVENT_DATA"
    with pytest.raises(RealtimeError) as exc_info:
        RealtimeEvent(topic="orders", data=None, event="bad\nevent")
    assert exc_info.value.code == "INVALID_EVENT_FIELD"
    with pytest.raises(RealtimeError) as exc_info:
        RealtimeEvent(topic="orders", data=None, event_id="1\r\ninjected")
    assert exc_info.value.code == "INVALID_EVENT_FIELD"


def test_event_data_is_json_snapshot_detached_from_caller() -> None:
    payload = {"status": "created"}
    event = RealtimeEvent(topic="orders", data=payload)
    payload["status"] = "changed"
    assert event.data == {"status": "created"}


def test_broker_configuration_validation() -> None:
    with pytest.raises(ValueError):
        RealtimeBroker(max_queue_size=0)
    with pytest.raises(TypeError):
        RealtimeBroker(max_queue_size=True)
    with pytest.raises(ValueError):
        RealtimeBroker(max_topics=0)
    with pytest.raises(TypeError):
        RealtimeBroker(error_handler="not-callable")
