"""WebUI：一个 aiohttp 应用 + 一份不打包的前端。

预编译的前端框架（Vue dist 几 MB）改一个字段就要重新 build。
这里前端就是一个 HTML 文件，用原生 JS 调 REST，改起来直接改文本。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from aiohttp import WSMsgType, web

from roselia.log import get_logger
from roselia.version import __version__

log = get_logger("webui")

__all__ = ["WebUI"]

_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# 需要脱敏的配置键
_SECRET_KEYS = ("api_key", "access_token", "token", "bot_token")


class _LogBroadcaster(logging.Handler):
    """把日志推给所有连着的 WebSocket。"""

    def __init__(self) -> None:
        super().__init__()
        self.queues: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def emit(self, record: logging.LogRecord) -> None:
        if self.loop is None or self.loop.is_closed():
            return
        try:
            message = self.format(record)
        except Exception:
            return
        payload = {
            "time": time.strftime("%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "name": record.name,
            "message": record.getMessage(),
        }
        for queue in list(self.queues):
            try:
                self.loop.call_soon_threadsafe(queue.put_nowait, payload)
            except Exception:
                pass


class WebUI:
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.config = bot.config
        self.host = str(self.config.get("webui.host", "127.0.0.1"))
        self.port = int(self.config.get("webui.port", 5008))
        self.token = str(self.config.get("webui.token", "") or "")
        self._runner: web.AppRunner | None = None
        self._broadcaster = _LogBroadcaster()
        self._broadcaster.setFormatter(logging.Formatter("%(message)s"))
        self._sockets: set[web.WebSocketResponse] = set()

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        app = web.Application(middlewares=[self._auth_middleware])
        app.add_routes([
            web.get("/", self._index),
            web.get("/api/status", self._status),
            web.get("/api/plugins", self._plugins),
            web.post("/api/plugins/{name}/toggle", self._toggle_plugin),
            web.post("/api/plugins/{name}/reload", self._reload_plugin),
            web.get("/api/config", self._get_config),
            web.post("/api/config", self._set_config),
            web.get("/api/memory", self._memory),
            web.get("/api/memory/{scope:.+}", self._memory_detail),
            web.delete("/api/memory/{scope:.+}", self._memory_clear),
            web.get("/api/tasks", self._tasks),
            web.delete("/api/tasks/{task_id}", self._task_delete),
            web.get("/api/tools", self._tools),
            web.post("/api/chat", self._chat),
            web.get("/ws", self._ws),
            web.get("/{tail:.*}", self._static),
        ])

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()

        self._broadcaster.loop = asyncio.get_running_loop()
        logging.getLogger().addHandler(self._broadcaster)
        log.info("WebUI 已启动：http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        logging.getLogger().removeHandler(self._broadcaster)
        for socket in list(self._sockets):
            try:
                await socket.close()
            except Exception:
                pass
        self._sockets.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------ 中间件
    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        if self.token:
            supplied = (
                request.query.get("token")
                or request.headers.get("X-Token")
                or (request.headers.get("Authorization", "").replace("Bearer ", ""))
            )
            if supplied != self.token:
                return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        # 没设 token：只允许本机访问。监听在 127.0.0.1 时天然满足；
        # 但如果配置成了 0.0.0.0 对外暴露，就必须再按来源 IP 兜一层，
        # 否则任何人都能改配置、清记忆、调工具。
        if self._is_loopback():
            return await handler(request)

        peer = request.remote or ""
        if peer in ("127.0.0.1", "::1", "localhost"):
            return await handler(request)
        return web.json_response(
            {"error": "WebUI 未设置 token，拒绝外部访问"}, status=403
        )

    def _is_loopback(self) -> bool:
        return self.host in ("127.0.0.1", "::1", "localhost")

    # ------------------------------------------------------------ 页面
    async def _index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(os.path.join(_STATIC, "index.html"))

    async def _static(self, request: web.Request) -> web.StreamResponse:
        path = os.path.normpath(os.path.join(_STATIC, request.match_info["tail"]))
        if path.startswith(_STATIC) and os.path.isfile(path):
            return web.FileResponse(path)
        raise web.HTTPNotFound()

    # ------------------------------------------------------------ API
    async def _status(self, request: web.Request) -> web.Response:
        data = self.bot.status()
        data["version"] = __version__
        data["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return web.json_response(data)

    async def _plugins(self, request: web.Request) -> web.Response:
        return web.json_response({"plugins": self.bot.plugins.describe()})

    async def _toggle_plugin(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        body = await self._json(request)
        enabled = bool(body.get("enabled", True))
        self.bot.plugins.set_enabled(name, enabled)
        if enabled:
            await self.bot.plugins.enable_runtime(name)
        else:
            await self.bot.plugins.unload(name)
        return web.json_response({"ok": True, "name": name, "enabled": enabled})

    async def _reload_plugin(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        ok = await self.bot.plugins.reload(name)
        return web.json_response({"ok": ok})

    async def _get_config(self, request: web.Request) -> web.Response:
        data = self.config.as_dict()
        return web.json_response({"config": self._mask(data)})

    async def _set_config(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        updates = body.get("updates") or {}
        if not isinstance(updates, dict):
            return web.json_response({"error": "updates 必须是对象"}, status=400)
        for dotted, value in updates.items():
            self.config.set(str(dotted), value, save=False)
        self.config.save()
        return web.json_response({"ok": True, "count": len(updates)})

    async def _memory(self, request: web.Request) -> web.Response:
        memory = self.bot.memory
        return web.json_response({
            "stats": memory.stats() if memory else {},
            "scopes": memory.scopes(50) if memory else [],
        })

    async def _memory_detail(self, request: web.Request) -> web.Response:
        scope = request.match_info["scope"]
        limit = int(request.query.get("limit", 100))
        rows = self.bot.memory.history(scope, limit=limit) if self.bot.memory else []
        return web.json_response({"scope": scope, "messages": rows})

    async def _memory_clear(self, request: web.Request) -> web.Response:
        scope = request.match_info["scope"]
        count = self.bot.memory.clear_scope(scope) if self.bot.memory else 0
        return web.json_response({"ok": True, "removed": count})

    async def _tasks(self, request: web.Request) -> web.Response:
        return web.json_response({"tasks": self.bot.scheduler.tasks() if self.bot.scheduler else []})

    async def _task_delete(self, request: web.Request) -> web.Response:
        ok = self.bot.scheduler.remove(request.match_info["task_id"]) if self.bot.scheduler else False
        return web.json_response({"ok": ok})

    async def _tools(self, request: web.Request) -> web.Response:
        return web.json_response({"tools": self.bot.tools.describe() if self.bot.tools else []})

    async def _chat(self, request: web.Request) -> web.Response:
        """调试用对话：直接打模型，不经过协议端，也不会发到 QQ。"""
        body = await self._json(request)
        text = str(body.get("text") or "").strip()
        scope = str(body.get("scope") or "webui:console")
        if not text:
            return web.json_response({"error": "空消息"}, status=400)
        if not self.bot.llm.available:
            return web.json_response({"error": "未配置 api_key"}, status=400)

        from roselia.llm.agent import Agent
        from roselia.llm.types import Message

        system = str(self.config.get("llm.persona", "")).replace("{bot_name}", self.bot.name)
        messages = [Message(role="system", content=system)]
        for row in self.bot.memory.history(scope, limit=20):
            role = "assistant" if row.get("role") == "assistant" else "user"
            messages.append(Message(role=role, content=str(row.get("content") or "")))
        messages.append(Message(role="user", content=text))

        self.bot.memory.add_message(scope, text, role="user")
        agent = Agent(self.bot.llm, self.bot.tools, self.config)
        try:
            result = await agent.run(messages, ctx=None,
                                     tool_declarations=self.bot.tools.declarations(limit=12))
        except Exception as exc:
            log.exception("WebUI 对话失败")
            return web.json_response({"error": str(exc)}, status=500)

        self.bot.memory.add_message(scope, result.text, role="assistant")
        return web.json_response({"text": result.text, "steps": result.steps,
                                  "tools": result.tool_calls})

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse(heartbeat=25)
        await socket.prepare(request)
        self._sockets.add(socket)

        queue: asyncio.Queue = asyncio.Queue(maxsize=300)
        self._broadcaster.queues.add(queue)
        try:
            await socket.send_json({"type": "hello", "version": __version__})
            while not socket.closed:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20)
                    await socket.send_json({"type": "log", **payload})
                except asyncio.TimeoutError:
                    await socket.send_json({"type": "ping", "t": time.time()})
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self._broadcaster.queues.discard(queue)
            self._sockets.discard(socket)
        return socket

    # ------------------------------------------------------------ 工具
    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _mask(cls, data: Any) -> Any:
        if isinstance(data, dict):
            out = {}
            for key, value in data.items():
                if any(secret in key for secret in _SECRET_KEYS) and isinstance(value, str) and value:
                    out[key] = value[:4] + "****" + value[-2:] if len(value) > 8 else "****"
                else:
                    out[key] = cls._mask(value)
            return out
        if isinstance(data, list):
            return [cls._mask(item) for item in data]
        return data
