"""上下文：一次事件处理期间的所有句柄。

如果 handler 签名是 ``(bot, event)``，每写一个功能都要把两个参数传到底；
这里收敛成一个 ``ctx``，同时把「回谁、怎么回」的语义也放进来。
"""

from __future__ import annotations

from typing import Any

from roselia.event.model import Event, MessageEvent
from roselia.message.chain import MessageChain
from roselia.message.segment import At, Image, Reply, Segment, Text, seg

__all__ = ["Context"]


class Context:
    __slots__ = ("bot", "event", "handled", "command", "args", "match", "extra")

    def __init__(self, bot: Any, event: Event) -> None:
        self.bot = bot
        self.event = event
        self.handled = False
        self.command: str = ""
        self.args: str = ""
        self.match: Any = None
        self.extra: dict[str, Any] = {}

    # ------------------------------------------------------------ 事件透传
    @property
    def chain(self) -> MessageChain:
        return getattr(self.event, "chain", MessageChain())

    @property
    def text(self) -> str:
        return getattr(self.event, "text", "")

    @property
    def pure_text(self) -> str:
        return getattr(self.event, "pure_text", "")

    @property
    def user_id(self) -> int:
        return int(getattr(self.event, "user_id", 0) or 0)

    @property
    def group_id(self) -> int:
        return int(getattr(self.event, "group_id", 0) or 0)

    @property
    def message_id(self) -> int:
        return int(getattr(self.event, "message_id", 0) or 0)

    @property
    def is_group(self) -> bool:
        return bool(getattr(self.event, "is_group", False))

    @property
    def nickname(self) -> str:
        sender = getattr(self.event, "sender", None)
        return getattr(sender, "display", "") if sender else ""

    @property
    def scope(self) -> str:
        return getattr(self.event, "scope", "")

    @property
    def config(self) -> Any:
        return self.bot.config

    @property
    def memory(self) -> Any:
        return self.bot.memory

    @property
    def llm(self) -> Any:
        return self.bot.llm

    # ------------------------------------------------------------ 回复
    async def send(self, content: Any, *, quote: bool = False, at: bool = False) -> Any:
        """在当前会话里发言。content 可以是字符串 / 段 / 段列表 / 消息链。"""
        chain = content if isinstance(content, MessageChain) else MessageChain(content)
        if at and self.is_group and self.user_id:
            chain = MessageChain([At(self.user_id)]) + chain
        return await self.bot.send_to_event(self.event, chain, quote=quote)

    reply = send

    async def send_group(self, group_id: int, content: Any, *, quote: bool = False) -> Any:
        return await self.bot.send_group(group_id, content, quote=quote)

    async def send_private(self, user_id: int, content: Any, *, quote: bool = False) -> Any:
        return await self.bot.send_private(user_id, content, quote=quote)

    # ------------------------------------------------------------ 便捷动作
    async def recall(self) -> bool:
        return await self.bot.recall(self.message_id)

    async def mute(self, user_id: int | None = None, duration: int = 60) -> bool:
        return await self.bot.mute(self.group_id, user_id or self.user_id, duration)

    async def poke(self, user_id: int | None = None) -> bool:
        target = user_id or self.user_id
        if self.is_group:
            return await self.bot.call_api("group_poke", group_id=self.group_id, user_id=target)
        return await self.bot.call_api("friend_poke", user_id=target)

    async def get_msg(self, message_id: int | None = None) -> Any:
        return await self.bot.get_msg(message_id or self.message_id)

    # ------------------------------------------------------------ 权限
    @property
    def is_master(self) -> bool:
        return self.config.is_master(self.user_id)

    @property
    def is_admin(self) -> bool:
        return self.config.is_admin(self.user_id)

    @property
    def is_group_admin(self) -> bool:
        sender = getattr(self.event, "sender", None)
        return bool(getattr(sender, "is_admin", False))

    @property
    def level(self) -> int:
        """整数权限等级：主人 999 / 管理员 100 / 自定义 0–99 / 默认 0。"""
        from roselia.core.permission import user_level
        return user_level(self.bot, self.user_id)

    def check(self, perm: Any) -> bool:
        """用权限策略判定当前上下文；``perm`` 可以是 Perm / 字符串 / 整数。"""
        from roselia.core.permission import (
            Perm, EVERYONE, MASTER, ADMIN, GROUP_ADMIN, LEVEL,
        )
        if perm is None or perm is True:
            return True
        if perm is False:
            return False
        if isinstance(perm, bool):
            return perm
        if isinstance(perm, int):
            return LEVEL(perm)(self)
        if isinstance(perm, str):
            key = perm.strip().lower()
            return {
                "master": MASTER, "admin": ADMIN,
                "group_admin": GROUP_ADMIN, "owner": MASTER,
            }.get(key, EVERYONE)(self)
        if isinstance(perm, Perm):
            return perm(self)
        return False

    # ------------------------------------------------------------ 调试
    def __repr__(self) -> str:
        return f"Context({type(self.event).__name__}, user={self.user_id}, group={self.group_id})"


def make_chain(*items: Any) -> MessageChain:
    return MessageChain(list(items))


__all__ = ["Context", "make_chain", "MessageEvent", "Segment", "Text", "Image", "At", "Reply", "seg"]
