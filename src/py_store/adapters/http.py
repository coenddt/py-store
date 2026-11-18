"""HTTP 拉取适配器（第三方接口 = 供数链路；py 侧，对齐执行文档 03 §4.3）。

与 ``nodejs-store/src/adapters/http.js`` 语义同构：

  - 只有 **pull** 能力，不可被 GQL 直接查询（禁注册为 ``datasource`` kind）；
  - 只做「请求 → 规范化 → 返回 ``list[dict]``」，**禁 filter / 排序 / 聚合**（无下推能力）；
  - 失败一律**显式抛错**（禁静默成空数组）：非 2xx / 响应体非 JSON / ``pick`` 结果非 list
    均抛 ``HttpAdapterError``；成功且 0 条 ⇒ 返回 ``[]``（合法结果，与失败可区分）；
  - 不做重试、不做分页循环。

HTTP 客户端用**标准库** ``urllib.request``（经 ``asyncio.to_thread`` 执行，避免阻塞事件循环），
不新增第三方依赖；允许注入 ``fetch_impl`` 供测试与自定义传输。

超时**恒有界**：``spec.timeout_ms`` 缺省 30000；传 0 / 负数 / 非数值抛 ``TypeError``，
不静默退回「无超时」。
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

__all__ = ["HttpAdapterError", "create_http_adapter"]

#: 缺省请求超时（毫秒）。供数链路必须有界失败——缺省不设超时会让 urllib 永久阻塞。
_DEFAULT_TIMEOUT_MS = 30_000


class HttpAdapterError(Exception):
    """HTTP 适配器错误（携 ``status`` / ``url``）。"""

    def __init__(
        self, message: str, status: int | None = None, url: str | None = None
    ) -> None:
        """携 HTTP ``status``（网络层失败为 None）与请求 ``url`` 供上层矩阵化映射"""
        super().__init__(message)
        self.name = "HttpAdapterError"
        self.status = status
        self.url = url


def _default_fetch(
    url: str,
    method: str,
    headers: dict[str, str] | None,
    body: str | None,
    timeout: float,
) -> tuple[int, str]:
    """标准库同步实现（由调用方经 ``asyncio.to_thread`` 执行）；返回 ``(status, text)``。"""
    # scheme 白名单：禁 file:// / ftp:// 等非 HTTP 传输面（SSRF 面 = HTTP/HTTPS 本身）
    if urllib.parse.urlparse(url).scheme.lower() not in ("http", "https"):
        raise HttpAdapterError(f"仅支持 http/https scheme，收到：{url!r}", 400, url)
    data = body.encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _resolve_timeout_s(value: Any) -> float:
    """把 ``spec.timeout_ms`` 解析成正的秒数。

    缺省（None）取 :data:`_DEFAULT_TIMEOUT_MS`；``0`` / 负数 / 布尔 / 非数值一律
    ``TypeError``——**不允许静默退回「无超时」**，那会让请求永久挂起且无任何告警。
    """
    if value is None:
        return _DEFAULT_TIMEOUT_MS / 1000
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"timeout_ms 必须是正数（毫秒），收到：{value!r}")
    if value <= 0:
        raise TypeError(
            f"timeout_ms 必须是正数（毫秒），收到：{value!r}（传 0/负数即无超时，不被接受）"
        )
    return float(value) / 1000


def create_http_adapter(spec: dict[str, Any]) -> dict[str, Any]:
    """创建 HTTP 拉取适配器。

    :param spec: ``{'base_url', 'method'='GET', 'headers', 'path'(params)->str,
        'pick'(json)->list, 'map'(row)->dict, 'fetch_impl', 'timeout_ms'=30000}``。
        ``timeout_ms`` 为单位毫秒的正数，缺省 30000；传 0 / 负数 / 非数值抛 ``TypeError``
        （不静默退回无超时）。
    :returns: ``{'fetch': async (params=None) -> list[dict]}``
    """
    if not spec or not spec.get("base_url"):
        raise TypeError("create_http_adapter 需要 spec.base_url")
    base_url = spec["base_url"]
    method = spec.get("method", "GET")
    headers = spec.get("headers")
    path_fn: Callable[..., Any] | None = spec.get("path")
    pick: Callable[..., Any] | None = spec.get("pick")
    map_fn: Callable[..., Any] | None = spec.get("map")
    fetch_impl: Callable[..., Any] | None = spec.get("fetch_impl")
    timeout_s = _resolve_timeout_s(spec.get("timeout_ms"))
    fetch = fetch_impl or _default_fetch

    async def fetch_docs(params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """拉取文档：拼 URL → to_thread 同步 fetch → 状态码/JSON/pick/map 校验，全部显式 Err"""
        params = params or {}
        url = path_fn(params) if path_fn else base_url
        hdrs = dict(headers or {})
        body = None
        if method == "POST":
            hdrs.setdefault("content-type", "application/json")
            body = json.dumps(params)

        try:
            status, text = await asyncio.to_thread(
                fetch, url, method, hdrs, body, timeout_s
            )
        except HttpAdapterError:
            raise
        except Exception as e:  # 网络层错误 ⇒ 显式 Err（禁静默）
            raise HttpAdapterError(f"HTTP 请求失败 {url}: {e}", None, url) from e

        if not (200 <= status < 300):
            raise HttpAdapterError(f"HTTP {status} {url}", status, url)

        try:
            payload = json.loads(text)
        except (ValueError, TypeError) as e:
            raise HttpAdapterError(
                f"HTTP 响应非 JSON {url}: {str(text)[:200]}", status, url
            ) from e

        rows = pick(payload) if pick else payload
        if not isinstance(rows, list):
            raise HttpAdapterError(
                f"HTTP 响应结构非数组 {url}: pick 返回 {type(rows).__name__}",
                status,
                url,
            )

        return [map_fn(r) for r in rows] if map_fn else rows

    return {"fetch": fetch_docs}
