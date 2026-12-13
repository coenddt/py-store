"""Starlette/FastAPI 一键挂载。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .bus import RealtimeBroker
from .sse import create_sse_endpoint
from .websocket import create_websocket_endpoint

__all__ = ["install_realtime"]


def install_realtime(
    app: Any,
    broker: RealtimeBroker,
    *,
    authorize: Callable[[Any, str], Any] | None = None,
    sse_path: str | None = "/-/realtime/sse",
    websocket_path: str | None = "/-/realtime/ws",
    resolve_sse_topics: Callable[[Any], Any] | None = None,
    resolve_websocket_topics: Callable[[Any], Any] | None = None,
    heartbeat_interval: float = 15.0,
    retry_ms: int | None = 3000,
) -> dict[str, str | None]:
    """把 SSE/WebSocket 路由挂载到 Starlette 或 FastAPI 应用。

    路径传 ``None`` 可只安装其中一种传输；返回实际安装路径，便于启动自检。
    """
    installed: dict[str, str | None] = {"sse": None, "websocket": None}
    if sse_path is not None:
        app.add_route(
            sse_path,
            create_sse_endpoint(
                broker,
                authorize=authorize,
                resolve_topics=resolve_sse_topics,
                heartbeat_interval=heartbeat_interval,
                retry_ms=retry_ms,
            ),
            methods=["GET"],
        )
        installed["sse"] = sse_path
    if websocket_path is not None:
        add_websocket_route = getattr(app, "add_websocket_route", None)
        if add_websocket_route is None:
            add_websocket_route = app.router.add_websocket_route
        add_websocket_route(
            websocket_path,
            create_websocket_endpoint(
                broker,
                authorize=authorize,
                resolve_topics=resolve_websocket_topics,
                heartbeat_interval=heartbeat_interval,
            ),
        )
        installed["websocket"] = websocket_path
    return installed
