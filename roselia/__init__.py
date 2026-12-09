"""Roselia —— 轻量 QQ 机器人框架。

对外只暴露插件作者需要的东西：

    from roselia import Plugin, Context, Text, Image, At

    plugin = Plugin("echo", "复读")

    @plugin.command("复读")
    async def echo(ctx: Context):
        await ctx.reply(ctx.args)
"""

from roselia.version import __version__

from roselia.core.bot import Bot
from roselia.core.context import Context
from roselia.event.bus import Bus
from roselia.event.model import (
    Event, MessageEvent, GroupMessageEvent, PrivateMessageEvent,
    NoticeEvent, GroupIncreaseEvent, GroupDecreaseEvent, GroupBanEvent,
    GroupAdminEvent, GroupRecallEvent, FriendAddEvent, PokeEvent,
    RequestEvent, FriendRequestEvent, GroupRequestEvent,
    MetaEvent, LifecycleEvent, HeartbeatEvent, Sender,
)
from roselia.llm.types import Message, ToolCall
from roselia.message.chain import MessageChain
from roselia.message.segment import (
    At, Dice, Face, File, Forward, Image, Json, Markdown, Mface, Music,
    Node, Poke, Record, Reply, Rps, Segment, Shake, Share, Text, Video, Xml,
)
from roselia.plugin.api import Plugin
from roselia.core.permission import (
    Perm, EVERYONE, MASTER, ADMIN, GROUP_ADMIN, GROUP, PRIVATE,
    LEVEL, IN_GROUPS, FROM_USERS,
)

__all__ = [
    "__version__",
    # 核心
    "Bot", "Context", "Plugin", "Bus",
    # 权限策略
    "Perm", "EVERYONE", "MASTER", "ADMIN", "GROUP_ADMIN", "GROUP", "PRIVATE",
    "LEVEL", "IN_GROUPS", "FROM_USERS",
    # 事件
    "Event", "MessageEvent", "GroupMessageEvent", "PrivateMessageEvent",
    "NoticeEvent", "GroupIncreaseEvent", "GroupDecreaseEvent", "GroupBanEvent",
    "GroupAdminEvent", "GroupRecallEvent", "FriendAddEvent", "PokeEvent",
    "RequestEvent", "FriendRequestEvent", "GroupRequestEvent",
    "MetaEvent", "LifecycleEvent", "HeartbeatEvent", "Sender",
    # 消息
    "MessageChain", "Message", "ToolCall", "Segment",
    "Text", "Image", "At", "Face", "Reply", "Record", "Video", "File",
    "Json", "Xml", "Forward", "Node", "Poke", "Dice", "Rps", "Shake",
    "Music", "Share", "Markdown", "Mface",
]
