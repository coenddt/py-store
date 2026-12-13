from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from storepy_realtime import RealtimeBroker
from storepy_realtime.asgi import install_realtime


def test_fastapi_installs_sse_and_websocket_routes() -> None:
    broker = RealtimeBroker()
    app = FastAPI()

    async def authorize(_connection, topic: str) -> bool:
        return topic == "orders"

    paths = install_realtime(app, broker, authorize=authorize)
    assert paths == {
        "sse": "/-/realtime/sse",
        "websocket": "/-/realtime/ws",
    }

    with TestClient(app) as client:
        denied = client.get("/-/realtime/sse?topic=secret")
        assert denied.status_code == 403
        assert denied.json()["detail"]["code"] == "FORBIDDEN"

        with client.websocket_connect("/-/realtime/ws?topic=orders") as websocket:
            assert websocket.receive_json() == {
                "type": "ready",
                "topics": ["orders"],
            }
