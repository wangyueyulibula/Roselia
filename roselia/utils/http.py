"""HTTP 小工具：一个共享 session，省掉每个插件自己建连接池。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import aiohttp

from roselia.log import get_logger

log = get_logger("http")

__all__ = ["http", "Http", "download", "resolve_proxy"]

_session: aiohttp.ClientSession | None = None
_proxy: str = ""
_lock = asyncio.Lock()

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}


def resolve_proxy(config: Any = None) -> str:
    global _proxy
    if config is not None:
        _proxy = str(config.get("proxy.http", "") or "")
    return _proxy


async def _get_session() -> aiohttp.ClientSession:
    global _session
    async with _lock:
        if _session is None or _session.closed:
            _session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers=DEFAULT_HEADERS,
            )
    return _session


class Http:
    """极简 HTTP 客户端。"""

    async def request(self, method: str, url: str, *, retries: int = 2,
                      **kwargs: Any) -> aiohttp.ClientResponse:
        session = await _get_session()
        if _proxy and "proxy" not in kwargs:
            kwargs["proxy"] = _proxy
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return await session.request(method, url, **kwargs)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = exc
                if attempt < retries:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise last or RuntimeError("请求失败")

    async def get(self, url: str, **kwargs: Any) -> aiohttp.ClientResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> aiohttp.ClientResponse:
        return await self.request("POST", url, **kwargs)

    async def get_text(self, url: str, encoding: str = "utf-8", **kwargs: Any) -> str:
        response = await self.get(url, **kwargs)
        try:
            raw = await response.read()
        finally:
            response.release()
        return raw.decode(encoding, "ignore")

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        response = await self.get(url, **kwargs)
        try:
            text = await response.text()
        finally:
            response.release()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            log.warning("响应不是 JSON（%.100s）", text)
            return None

    async def post_json(self, url: str, payload: Any = None, **kwargs: Any) -> Any:
        response = await self.post(url, json=payload, **kwargs)
        try:
            text = await response.text()
        finally:
            response.release()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"_raw": text}

    async def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        response = await self.get(url, **kwargs)
        try:
            return await response.read()
        finally:
            response.release()

    async def close(self) -> None:
        global _session
        if _session is not None and not _session.closed:
            await _session.close()
        _session = None


http = Http()


async def download(url: str, path: str | None = None, timeout: int = 60) -> str:
    """下载到本地，返回路径。path 为空则落在 data/cache 下。"""
    if not path:
        os.makedirs("data/cache", exist_ok=True)
        path = os.path.join("data/cache", f"{int(time.time() * 1000)}.bin")
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    data = await http.get_bytes(url)
    with open(path, "wb") as fp:
        fp.write(data)
    return path
