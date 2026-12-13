from __future__ import annotations

import asyncio

from starlette.applications import Starlette
from starlette.testclient import TestClient

from storepy_realtime import RealtimeBroker
from storepy_realtime.asgi import install_realtime
from storepy_realtime.websocket import create_websocket_endpoint


def _app(broker: RealtimeBroker, authorize=lambda _ws, _topic: True) -> Starlette:
    app = Starlette()
    app.router.add_websocket_route(
        "/ws", create_websocket_endpoint(broker, authorize=authorize)
    )
    return app


def test_websocket_ready_pong_and_event() -> None:
    broker = RealtimeBroker()
    with TestClient(_app(broker)) as client:
        with client.websocket_connect("/ws?topic=orders&topic=users") as ws:
            assert ws.receive_json() == {"type": "ready", "topics": ["orders", "users"]}
            ws.send_json({"type": "pong"})
            # pong 不产生响应；从另一线程向同一事件循环发布后应收到事件。
            async def publish_event() -> int:
                return await broker.publish(
                    "orders", {"id": "O1"}, event="created", event_id="1"
                )

            client.portal.call(publish_event)
            frame = ws.receive_json()
            assert frame == {
                "type": "event",
                "topic": "orders",
                "event": "created",
                "data": {"id": "O1"},
                "id": "1",
            }

        async def wait_until_closed() -> None:
            for _ in range(100):
                if broker.subscription_count == 0:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("WebSocket 断开后订阅未清理")

        client.portal.call(wait_until_closed)


def test_websocket_sends_heartbeat_and_cleans_up() -> None:
    broker = RealtimeBroker()
    app = Starlette()
    app.router.add_websocket_route(
        "/ws",
        create_websocket_endpoint(broker, authorize=lambda _ws, _topic: True, heartbeat_interval=0.02),
    )
    with TestClient(app) as client:
        with client.websocket_connect("/ws?topic=orders") as ws:
            assert ws.receive_json()["type"] == "ready"
            assert ws.receive_json() == {"type": "ping"}


def test_websocket_forbidden_topic_error_and_close() -> None:
    broker = RealtimeBroker()
    with TestClient(_app(broker, authorize=lambda _ws, _topic: False)) as client:
        with client.websocket_connect("/ws?topic=secret") as ws:
            frame = ws.receive_json()
            assert frame["type"] == "error"
            assert frame["error"]["code"] == "FORBIDDEN"


def test_websocket_rejects_invalid_client_message() -> None:
    broker = RealtimeBroker()
    with TestClient(_app(broker)) as client:
        with client.websocket_connect("/ws?topic=orders") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_text("not-json")
            frame = ws.receive_json()
            assert frame["error"]["code"] == "UNSUPPORTED_CLIENT_MESSAGE"


def test_install_realtime_adds_only_requested_routes() -> None:
    app = Starlette()
    paths = install_realtime(
        app,
        RealtimeBroker(),
        authorize=lambda _conn, _topic: True,
        sse_path="/events",
        websocket_path=None,
    )
    assert paths == {"sse": "/events", "websocket": None}
    assert any(getattr(route, "path", None) == "/events" for route in app.routes)
    assert not any(getattr(route, "path", None) == "/-/realtime/ws" for route in app.routes)
