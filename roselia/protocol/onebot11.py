"""OneBot v11 协议实现。

三种接入方式共用一个 ``call`` 语义：

============  ==========================================  ==================
mode          说明                                        事件来源
============  ==========================================  ==================
ws_client     Roselia 主动连协议端的正向 WS                   同一条 WS
ws_server     Roselia 开反向 WS 端口，等协议端连进来           各连接的 WS
http          Roselia 调协议端 HTTP API                      协议端 POST webhook
============  ==========================================  ==================

把三种模式拆成三个类、再打补丁修接收循环，等于三份要同步维护的代码；
这里统一成一个类 + 一个 ``_dispatch_payload``，三种传输只是「怎么收、怎么发」。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import aiohttp
from aiohttp import web

from roselia.event.model import LifecycleEvent, MessageEvent, build_event
from roselia.log import get_logger
from roselia.protocol.base import EmitFn, Protocol, ProtocolError

log = get_logger("onebot11")


class OneBot11(Protocol):
    name = "onebot11"

    def __init__(self, config: Any, emit: EmitFn) -> None:
        super().__init__(config, emit)
        cfg = config.get("protocol.onebot11", {}) or {}
        self.mode: str = str(cfg.get("mode", "ws_client"))
        self.url: str = str(cfg.get("url", ""))
        self.api_base: str = str(cfg.get("api_base", "")).rstrip("/")
        self.token: str = str(cfg.get("access_token", "") or "")
        self.adapter_name: str = str(cfg.get("adapter_name", "any") or "any")
        self.reconnect_min = float(cfg.get("reconnect_min", 2))
        self.reconnect_max = float(cfg.get("reconnect_max", 30))
        server_cfg = cfg.get("server", {}) or {}
        self.server_host = str(server_cfg.get("host", "0.0.0.0"))
        self.server_port = int(server_cfg.get("port", 8080))
        self.server_path = str(server_cfg.get("path", "/onebot/v11/ws"))

        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._peers: list[aiohttp.web.WebSocketResponse] = []
        self._pending: dict[str, asyncio.Future] = {}
        self._tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self._closing = False
        self._seq = 0
        self.api_ok = 0
        self.api_fail = 0

    # ------------------------------------------------------------------ 工具
    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _endpoint(self, path: str) -> str:
        base = self.api_base
        if not base:
            base = "http://127.0.0.1:3000"
        return f"{base}{path}"

    # ------------------------------------------------------------------ 启动
    async def start(self) -> None:
        self._closing = False
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))

        if self.mode == "ws_client":
            if not self.url:
                log.error("onebot11 ws_client 模式缺少 url，跳过连接")
                return
            self._spawn(self._run_ws_client())
        elif self.mode == "ws_server":
            await self._start_reverse_server(with_webhook=False)
        elif self.mode == "http":
            await self._start_reverse_server(with_webhook=True)
        else:
            log.error("未知的 onebot11 mode：%s（可选 ws_client / ws_server / http）", self.mode)

    async def stop(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._ws = None

        for peer in list(self._peers):
            if not peer.closed:
                await peer.close()
        self._peers.clear()

        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()

        if self._session is not None:
            await self._session.close()
            self._session = None

        self._connected = False

    # ------------------------------------------------------------------ 正向 WS
    async def _run_ws_client(self) -> None:
        backoff = self.reconnect_min
        while not self._closing:
            try:
                log.info("正在连接 OneBot v11：%s", self.url)
                assert self._session is not None
                ws = await self._session.ws_connect(
                    self.url, headers=self._headers, heartbeat=30, max_msg_size=0
                )
                self._ws = ws
                self._connected = True
                backoff = self.reconnect_min
                log.info("OneBot v11 已连接")

                async for message in ws:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        await self._dispatch_payload(message.data)
                    elif message.type == aiohttp.WSMsgType.BINARY:
                        await self._dispatch_payload(message.data.decode("utf-8", "ignore"))
                    elif message.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                        break

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("OneBot 连接中断：%s", exc)
            finally:
                self._connected = False
                self._ws = None
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(ProtocolError("ws", "连接已断开"))
                self._pending.clear()

            if self._closing:
                break
            log.info("%.0f 秒后重连", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.8, self.reconnect_max)

    # ------------------------------------------------------------------ 反向 WS / webhook
    async def _start_reverse_server(self, with_webhook: bool) -> None:
        app = web.Application()
        app.router.add_get(self.server_path, self._handle_reverse_ws)
        if with_webhook:
            app.router.add_post("/onebot/v11/http", self._handle_webhook)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.server_host, self.server_port)
        await site.start()
        log.info("反向接入已监听 %s:%s%s", self.server_host, self.server_port,
                 "" if with_webhook else self.server_path)

    async def _handle_reverse_ws(self, request: web.Request) -> web.WebSocketResponse:
        if self.token:
            auth = request.headers.get("Authorization", "")
            if auth != f"Bearer {self.token}" and request.query.get("access_token") != self.token:
                return web.Response(status=401, text="invalid token")

        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
        await ws.prepare(request)
        self._peers.append(ws)
        self._connected = True
        log.info("协议端已接入反向 WS：%s", request.remote)

        try:
            async for message in ws:
                if message.type == aiohttp.WSMsgType.TEXT:
                    await self._dispatch_payload(message.data)
                elif message.type == aiohttp.WSMsgType.BINARY:
                    await self._dispatch_payload(message.data.decode("utf-8", "ignore"))
        finally:
            if ws in self._peers:
                self._peers.remove(ws)
            if not self._peers and self._ws is None:
                self._connected = False
            log.info("反向 WS 断开：%s", request.remote)
        return ws

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        if self.token and request.headers.get("Authorization", "") != f"Bearer {self.token}":
            return web.Response(status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.Response(status=400)
        self._connected = True
        await self._dispatch_payload(json.dumps(payload, ensure_ascii=False))
        return web.Response(status=204)

    # ------------------------------------------------------------------ 收包
    async def _dispatch_payload(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("收到非 JSON 数据：%.120s", raw)
            return

        # API 响应
        if "echo" in data and "status" in data:
            future = self._pending.pop(str(data["echo"]), None)
            if future and not future.done():
                future.set_result(data)
            return

        event = build_event(data, source="onebot11")
        if event is None:
            log.debug("无法识别的事件：%s", str(data)[:200])
            return

        if isinstance(event, LifecycleEvent) and event.self_id:
            if self.self_id != event.self_id:
                log.info("协议端上报 self_id=%s", event.self_id)
            self.self_id = event.self_id
            self._connected = True

        # 自己的消息直接丢弃（部分实现会回显）
        if (isinstance(event, MessageEvent) and event.self_id
                and event.user_id == event.self_id):
            return

        try:
            await self._emit(event)
        except Exception:
            log.exception("事件分发失败")

    # ------------------------------------------------------------------ 发送
    async def call(self, action: str, **params: Any) -> dict[str, Any]:
        if self.mode == "http" and self._ws is None and not self._peers:
            return await self._call_http(action, params)
        if self._ws is not None and not self._ws.closed:
            return await self._call_ws(self._ws, action, params)
        if self._peers:
            return await self._call_ws(self._peers[0], action, params)
        if self.mode == "http":
            return await self._call_http(action, params)
        raise ProtocolError(action, "未连接到协议端")

    async def _call_ws(self, ws: aiohttp.ClientWebSocketResponse, action: str,
                       params: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        echo = f"roselia-{self._seq}-{uuid.uuid4().hex[:6]}"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        try:
            await ws.send_json({"action": action, "params": params, "echo": echo})
            result = await asyncio.wait_for(future, timeout=60)
        except asyncio.TimeoutError:
            self._pending.pop(echo, None)
            self.api_fail += 1
            raise ProtocolError(action, "调用超时") from None
        except Exception as exc:
            self._pending.pop(echo, None)
            self.api_fail += 1
            raise ProtocolError(action, f"发送失败：{exc}") from exc

        self._check(action, result)
        self.api_ok += 1
        return result

    async def _call_http(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._session is not None, "协议未启动"
        url = self._endpoint(f"/{action}")
        try:
            async with self._session.post(url, json=params, headers=self._headers) as resp:
                if resp.status >= 400:
                    self.api_fail += 1
                    raise ProtocolError(action, f"HTTP {resp.status}")
                result = await resp.json(content_type=None)
        except ProtocolError:
            raise
        except Exception as exc:
            self.api_fail += 1
            raise ProtocolError(action, f"请求失败：{exc}") from exc
        self._check(action, result)
        self.api_ok += 1
        return result

    @staticmethod
    def _check(action: str, result: dict[str, Any]) -> None:
        status = str(result.get("status", "ok"))
        retcode = result.get("retcode", 0)
        if status in ("failed", "error") or (isinstance(retcode, int) and retcode < 0):
            raise ProtocolError(action, str(result.get("message") or result.get("wording") or "调用失败"), retcode)

    def describe(self) -> dict[str, Any]:
        data = super().describe()
        data.update({"mode": self.mode, "api_ok": self.api_ok, "api_fail": self.api_fail})
        return data
