"""Bot：把配置、协议、总线、记忆、模型、插件粘在一起的中枢。

分层原则：
- ``Bot`` 只知道「怎么发消息」和「有哪些能力组件」；
- 业务规则（什么时候回、回什么）全在插件里；
- 协议差异全在 ``protocol/`` 里。

这样换协议、换模型、换存储都不用动业务代码。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from roselia.config import Config
from roselia.core.context import Context
from roselia.event.bus import Bus
from roselia.event.model import Event, MessageEvent
from roselia.log import get_logger
from roselia.message.chain import MessageChain
from roselia.message.segment import Reply
from roselia.protocol import Protocol, ProtocolError, create_protocol

log = get_logger("bot")


class Bot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.bus = Bus()
        self.protocol: Protocol = create_protocol(config, self._on_event)
        self.started_at = 0.0

        # 以下组件在 start() 中惰性初始化，避免模块循环导入
        self.memory: Any = None
        self.llm: Any = None
        self.tools: Any = None
        self.scheduler: Any = None
        self.plugins: Any = None
        self.webui: Any = None

        self._ready = asyncio.Event()
        self._closing = False
        self.message_count = 0
        self.error_count = 0

    # ------------------------------------------------------------ 基础属性
    @property
    def id(self) -> int:
        return int(self.protocol.self_id or self.config.get("bot.self_id", 0) or 0)

    @property
    def name(self) -> str:
        return self.config.bot_name

    @property
    def connected(self) -> bool:
        return self.protocol.connected

    @property
    def uptime(self) -> float:
        return time.time() - self.started_at if self.started_at else 0.0

    # ------------------------------------------------------------ 生命周期
    async def prepare(self) -> "Bot":
        """初始化除协议连接之外的所有组件。

        ``--check`` 模式也走这里：能验证配置、插件、工具、记忆是否正常，
        但不会去连协议端，所以不会和正在跑的机器人抢消息。
        """
        from roselia.llm import LLMClient, ToolRegistry
        from roselia.memory import Memory
        from roselia.plugin.loader import PluginManager
        from roselia.scheduler import Scheduler

        self.memory = Memory(self.config)
        await self.memory.open()

        self.tools = ToolRegistry(self)
        self.llm = LLMClient(self.config)
        self.scheduler = Scheduler(self.config, self)

        self.plugins = PluginManager(self)
        await self.plugins.load_all()
        return self

    async def start(self) -> None:
        self.started_at = time.time()
        await self.prepare()

        if self.config.get("scheduler.enable", True):
            await self.scheduler.start()

        await self.protocol.start()
        log.info("Roselia 已启动，协议=%s 模式=%s", self.protocol.name,
                 getattr(self.protocol, "mode", "-"))
        self._ready.set()

    async def stop(self) -> None:
        self._closing = True
        if self.webui is not None:
            await self.webui.stop()
        if self.scheduler is not None:
            await self.scheduler.stop()
        if self.plugins is not None:
            await self.plugins.unload_all()
        await self.protocol.stop()
        if self.llm is not None:
            await self.llm.close()
        if self.memory is not None:
            await self.memory.close()
        log.info("Roselia 已停止")

    async def wait_ready(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # ------------------------------------------------------------ 事件入口
    async def _on_event(self, event: Event) -> None:
        if self._closing:
            return
        ctx = Context(self, event)
        if isinstance(event, MessageEvent):
            self.message_count += 1
        try:
            await self.bus.dispatch(ctx)
        except Exception:
            self.error_count += 1
            log.exception("事件处理未捕获异常：%s", type(event).__name__)

    async def emit(self, event: Event) -> None:
        """从内部注入事件（WebUI 模拟消息、定时任务等）。"""
        await self._on_event(event)

    # ------------------------------------------------------------ 发送
    async def call_api(self, action: str, **params: Any) -> Any:
        """调用协议 API，失败返回 None 而不是抛异常（业务侧大多不关心失败原因）。"""
        try:
            response = await self.protocol.call(action, **params)
            return response.get("data")
        except ProtocolError as exc:
            log.warning("API 调用失败：%s", exc)
            return None
        except Exception as exc:
            log.warning("API 调用异常 %s：%s", action, exc)
            return None

    async def call_api_strict(self, action: str, **params: Any) -> Any:
        response = await self.protocol.call(action, **params)
        return response.get("data")

    async def send_group(self, group_id: int, content: Any, *, quote: int | None = None) -> Any:
        chain = content if isinstance(content, MessageChain) else MessageChain(content)
        if quote:
            chain = MessageChain([Reply(quote)]) + chain
        data = await self.call_api("send_group_msg", group_id=int(group_id),
                                   message=chain.to_onebot())
        return (data or {}).get("message_id")

    async def send_private(self, user_id: int, content: Any, *, quote: int | None = None) -> Any:
        chain = content if isinstance(content, MessageChain) else MessageChain(content)
        if quote:
            chain = MessageChain([Reply(quote)]) + chain
        data = await self.call_api("send_private_msg", user_id=int(user_id),
                                   message=chain.to_onebot())
        return (data or {}).get("message_id")

    async def send_to_event(self, event: Event, content: Any, *, quote: bool = False) -> Any:
        chain = content if isinstance(content, MessageChain) else MessageChain(content)
        if not isinstance(event, MessageEvent):
            return None
        quote_id = int(event.message_id) if (quote and event.message_id) else None
        if event.is_group:
            return await self.send_group(event.group_id, chain, quote=quote_id)
        return await self.send_private(event.user_id, chain, quote=quote_id)

    # ------------------------------------------------------------ 常用动作
    async def recall(self, message_id: int) -> bool:
        return await self.call_api("delete_msg", message_id=int(message_id)) is not None

    async def mute(self, group_id: int, user_id: int, duration: int = 60) -> bool:
        return await self.call_api(
            "set_group_ban", group_id=int(group_id), user_id=int(user_id),
            duration=int(duration),
        ) is not None

    async def unmute(self, group_id: int, user_id: int) -> bool:
        return await self.mute(group_id, user_id, 0)

    async def mute_all(self, group_id: int, enable: bool = True) -> bool:
        return await self.call_api(
            "set_group_whole_ban", group_id=int(group_id), enable=bool(enable)
        ) is not None

    async def kick(self, group_id: int, user_id: int, reject: bool = False) -> bool:
        return await self.call_api(
            "set_group_kick", group_id=int(group_id), user_id=int(user_id),
            reject_add_request=bool(reject),
        ) is not None

    async def set_card(self, group_id: int, user_id: int, card: str) -> bool:
        return await self.call_api(
            "set_group_card", group_id=int(group_id), user_id=int(user_id), card=card
        ) is not None

    async def get_msg(self, message_id: int) -> dict[str, Any] | None:
        return await self.call_api("get_msg", message_id=int(message_id))

    async def get_member_info(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.call_api(
            "get_group_member_info", group_id=int(group_id), user_id=int(user_id),
            no_cache=True,
        )

    async def get_group_list(self) -> list[dict[str, Any]]:
        return await self.call_api("get_group_list") or []

    async def get_friend_list(self) -> list[dict[str, Any]]:
        return await self.call_api("get_friend_list") or []

    async def get_stranger_info(self, user_id: int) -> dict[str, Any] | None:
        return await self.call_api("get_stranger_info", user_id=int(user_id), no_cache=True)

    async def set_friend_add_request(self, flag: str, approve: bool = True) -> bool:
        return await self.call_api(
            "set_friend_add_request", flag=flag, approve=bool(approve)
        ) is not None

    async def set_group_add_request(self, flag: str, approve: bool = True,
                                    reason: str = "") -> bool:
        return await self.call_api(
            "set_group_add_request", flag=flag, sub_type="add",
            approve=bool(approve), reason=reason,
        ) is not None

    # ------------------------------------------------------------ 观测
    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "self_id": self.id,
            "uptime": round(self.uptime, 1),
            "connected": self.connected,
            "messages": self.message_count,
            "errors": self.error_count,
            "protocol": self.protocol.describe(),
            "bus": dict(self.bus.stats),
            "handlers": len(self.bus),
            "plugins": self.plugins.names() if self.plugins else [],
            "memory": self.memory.stats() if self.memory else {},
            "llm": self.llm.describe() if self.llm else {},
            "tools": self.tools.stats() if self.tools else {},
            "scheduler": self.scheduler.describe() if self.scheduler else {},
        }
