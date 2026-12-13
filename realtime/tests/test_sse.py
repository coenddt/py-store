from __future__ import annotations

import asyncio

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from storepy_realtime import RealtimeBroker, RealtimeEvent
from storepy_realtime.sse import create_sse_endpoint, format_sse


def test_format_sse_contains_event_id_and_json_data() -> None:
    frame = format_sse(
        RealtimeEvent(topic="orders", data={"id": "O1", "n": 1}, event="created", event_id="7")
    )
    assert frame == 'event: created\nid: 7\ndata: {"id":"O1","n":1}\n\n'


def test_sse_rejects_missing_and_forbidden_topics() -> None:
    broker = RealtimeBroker()
    app = Starlette()
    app.add_route("/events", create_sse_endpoint(broker, authorize=lambda _r, _t: True))
    with TestClient(app) as client:
        missing = client.get("/events")
        assert missing.status_code == 400
        assert missing.json()["detail"]["code"] == "INVALID_TOPICS"

    denied_app = Starlette()
    denied_app.add_route(
        "/events", create_sse_endpoint(broker, authorize=lambda _r, _t: False)
    )
    with TestClient(denied_app) as client:
        denied = client.get("/events?topic=secret")
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "FORBIDDEN"


def test_sse_requires_explicit_authorizer() -> None:
    app = Starlette()
    app.add_route("/events", create_sse_endpoint(RealtimeBroker()))
    with TestClient(app) as client:
        response = client.get("/events?topic=orders")
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "AUTH_FORBIDDEN"


async def test_sse_replay_warning_does_not_stop_live_events() -> None:
    from starlette.requests import Request

    broker = RealtimeBroker()
    endpoint = create_sse_endpoint(
        broker, authorize=lambda _r, _t: True, retry_ms=None
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"topic=orders",
        "root_path": "",
        "headers": [(b"last-event-id", b"9")],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }
    sent: list[dict] = []
    request_sent = False

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def publish_soon() -> None:
        await asyncio.sleep(0.02)
        await broker.publish("orders", {"id": "O2"}, event="created")

    publisher = asyncio.create_task(publish_soon())

    async def send(message: dict) -> None:
        sent.append(message)
        if b"event: created" in message.get("body", b""):
            await broker.close()

    response = await endpoint(Request(scope, receive))
    try:
        await asyncio.wait_for(response(scope, receive, send), timeout=2)
    finally:
        await publisher
    body = b"".join(message.get("body", b"") for message in sent).decode()
    assert "event: error" in body
    assert '"code":"REPLAY_UNSUPPORTED"' in body
    assert "event: created" in body
    assert 'data: {"id":"O2"}' in body


async def test_sse_streams_published_event_and_cleans_up() -> None:
    from starlette.requests import Request

    broker = RealtimeBroker()
    endpoint = create_sse_endpoint(
        broker, authorize=lambda _r, _t: True, retry_ms=None
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"topic=orders",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }
    sent: list[dict] = []

    request_sent = False

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def publish_soon() -> None:
        await asyncio.sleep(0.02)
        await broker.publish("orders", {"id": "O1"}, event="created")

    publisher = asyncio.create_task(publish_soon())

    async def send(message: dict) -> None:
        sent.append(message)
        if b"event: created" in message.get("body", b""):
            await broker.close()

    response = await endpoint(Request(scope, receive))
    try:
        await asyncio.wait_for(response(scope, receive, send), timeout=2)
    finally:
        await publisher
    body = b"".join(message.get("body", b"") for message in sent).decode()
    assert ": connected" in body
    assert "event: created" in body
    assert 'data: {"id":"O1"}' in body
    assert broker.subscription_count == 0


async def test_sse_sends_heartbeat_without_cancelling_subscription() -> None:
    from starlette.requests import Request

    broker = RealtimeBroker()
    endpoint = create_sse_endpoint(
        broker,
        authorize=lambda _r, _t: True,
        retry_ms=None,
        heartbeat_interval=0.01,
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"topic=orders",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }
    bodies: list[bytes] = []
    request_sent = False

    async def receive() -> dict:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict) -> None:
        body = message.get("body", b"")
        bodies.append(body)
        if b": ping" in body:
            # 心跳后发布事件，验证订阅读取任务没有被心跳取消。
            await broker.publish("orders", {"after": "ping"})
        if b'"after":"ping"' in body:
            await broker.close()

    response = await endpoint(Request(scope, receive))
    await asyncio.wait_for(response(scope, receive, send), timeout=2)
    body = b"".join(bodies).decode()
    assert ": ping" in body
    assert 'data: {"after":"ping"}' in body
    assert broker.subscription_count == 0


@pytest.mark.parametrize("heartbeat", [0, -1, True])
def test_sse_rejects_invalid_heartbeat(heartbeat: float) -> None:
    with pytest.raises(ValueError):
        create_sse_endpoint(RealtimeBroker(), heartbeat_interval=heartbeat)
