"""事件模型与工厂。

OneBot v11 的 payload 直接映射成 dataclass，不做 pydantic 校验：
字段缺失一律给默认值，协议端各家实现（NapCat / LLOneBot / Lagrange / SnowLuma）
字段差异很大，强校验反而容易在奇怪的地方炸掉。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from roselia.message.chain import MessageChain

__all__ = [
    "Event", "MessageEvent", "GroupMessageEvent", "PrivateMessageEvent",
    "NoticeEvent", "GroupIncreaseEvent", "GroupDecreaseEvent", "GroupBanEvent",
    "GroupRecallEvent", "FriendAddEvent", "PokeEvent", "GroupAdminEvent",
    "RequestEvent", "FriendRequestEvent", "GroupRequestEvent",
    "MetaEvent", "LifecycleEvent", "HeartbeatEvent",
    "Sender", "build_event", "EVENT_TYPES",
]


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Sender:
    user_id: int = 0
    nickname: str = ""
    card: str = ""
    role: str = "member"  # owner | admin | member
    sex: str = ""
    age: int = 0
    area: str = ""
    title: str = ""

    @property
    def display(self) -> str:
        return self.card or self.nickname or str(self.user_id)

    @property
    def is_admin(self) -> bool:
        # 各家协议端对 role 的写法不统一：OneBot 用小写，有的适配器给
        # ``ADMINISTRATOR``，还有的会带空格。统一归一化后再比。
        return self.role.strip().lower() in ("owner", "admin", "administrator")


# --------------------------------------------------------------------------- #
# 基类
# --------------------------------------------------------------------------- #

@dataclass
class Event:
    post_type: str = ""
    time: int = 0
    self_id: int = 0
    source: str = "onebot11"          # qq / webui / milky / telegram / android
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return self.post_type


@dataclass
class MessageEvent(Event):
    message_type: str = "private"     # group | private
    sub_type: str = "normal"
    message_id: int = 0
    user_id: int = 0
    chain: MessageChain = field(default_factory=MessageChain)
    sender: Sender = field(default_factory=Sender)
    group_id: int = 0
    to_me: bool = False
    raw_message: str = ""

    # ------------------------------------------------------------ 便捷属性
    @property
    def text(self) -> str:
        """含 @ 与占位符的完整文本。"""
        return self.chain.to_text()

    @property
    def pure_text(self) -> str:
        """只保留纯文本段（去掉 @、图片占位）。"""
        return self.chain.only_text()

    @property
    def images(self) -> list[str]:
        return self.chain.image_urls

    @property
    def ats(self) -> list[str]:
        return [str(s.data.get("qq")) for s in self.chain.ats]

    @property
    def reply_id(self) -> Any:
        return self.chain.reply_id

    @property
    def is_group(self) -> bool:
        return self.message_type == "group"

    @property
    def is_private(self) -> bool:
        return self.message_type == "private"

    @property
    def scope(self) -> str:
        """会话作用域标识，用于记忆分片。"""
        return f"group:{self.group_id}" if self.is_group else f"private:{self.user_id}"

    @property
    def nickname(self) -> str:
        return self.sender.display

    def mentions(self, user_id: int | str) -> bool:
        return str(user_id) in self.ats

    def mentions_all(self) -> bool:
        return "0" in self.ats or "all" in self.ats


@dataclass
class GroupMessageEvent(MessageEvent):
    message_type: str = "group"


@dataclass
class PrivateMessageEvent(MessageEvent):
    message_type: str = "private"


# --------------------------------------------------------------------------- #
# 通知
# --------------------------------------------------------------------------- #

@dataclass
class NoticeEvent(Event):
    notice_type: str = ""
    user_id: int = 0
    group_id: int = 0
    operator_id: int = 0


@dataclass
class GroupIncreaseEvent(NoticeEvent):
    notice_type: str = "group_increase"
    sub_type: str = "approve"


@dataclass
class GroupDecreaseEvent(NoticeEvent):
    notice_type: str = "group_decrease"
    sub_type: str = "leave"


@dataclass
class GroupBanEvent(NoticeEvent):
    notice_type: str = "group_ban"
    sub_type: str = "ban"
    duration: int = 0


@dataclass
class GroupAdminEvent(NoticeEvent):
    notice_type: str = "group_admin"
    sub_type: str = "set"


@dataclass
class GroupRecallEvent(NoticeEvent):
    notice_type: str = "group_recall"
    message_id: int = 0


@dataclass
class FriendAddEvent(NoticeEvent):
    notice_type: str = "friend_add"


@dataclass
class PokeEvent(NoticeEvent):
    notice_type: str = "notify"
    sub_type: str = "poke"
    target_id: int = 0


# --------------------------------------------------------------------------- #
# 请求 / 元事件
# --------------------------------------------------------------------------- #

@dataclass
class RequestEvent(Event):
    request_type: str = ""
    user_id: int = 0
    group_id: int = 0
    comment: str = ""
    flag: str = ""
    sub_type: str = ""


@dataclass
class FriendRequestEvent(RequestEvent):
    request_type: str = "friend"


@dataclass
class GroupRequestEvent(RequestEvent):
    request_type: str = "group"


@dataclass
class MetaEvent(Event):
    meta_event_type: str = ""
    sub_type: str = ""


@dataclass
class LifecycleEvent(MetaEvent):
    meta_event_type: str = "lifecycle"


@dataclass
class HeartbeatEvent(MetaEvent):
    meta_event_type: str = "heartbeat"
    interval: int = 0
    online: bool = True


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #

EVENT_TYPES: dict[str, type[Event]] = {
    "group_increase": GroupIncreaseEvent,
    "group_decrease": GroupDecreaseEvent,
    "group_ban": GroupBanEvent,
    "group_admin": GroupAdminEvent,
    "group_recall": GroupRecallEvent,
    "friend_add": FriendAddEvent,
}


def _parse_sender(raw: dict[str, Any]) -> Sender:
    return Sender(
        user_id=_to_int(raw.get("user_id")),
        nickname=str(raw.get("nickname") or ""),
        card=str(raw.get("card") or ""),
        role=str(raw.get("role") or "member"),
        sex=str(raw.get("sex") or ""),
        age=_to_int(raw.get("age")),
        area=str(raw.get("area") or ""),
        title=str(raw.get("title") or ""),
    )


def build_event(data: dict[str, Any], source: str = "onebot11") -> Event | None:
    """把 OneBot/Milky 原始 payload 转成事件对象，无法识别时返回 None。"""
    post_type = data.get("post_type") or ""

    if post_type == "message":
        chain = MessageChain.from_onebot(data.get("message") or data.get("raw_message") or [])
        event_cls = GroupMessageEvent if data.get("message_type") == "group" else PrivateMessageEvent
        return event_cls(
            post_type="message",
            time=_to_int(data.get("time")),
            self_id=_to_int(data.get("self_id")),
            source=str(data.get("adapter_source") or source),
            raw=data,
            message_type=str(data.get("message_type") or "private"),
            sub_type=str(data.get("sub_type") or "normal"),
            message_id=_to_int(data.get("message_id")),
            user_id=_to_int(data.get("user_id")),
            group_id=_to_int(data.get("group_id")),
            chain=chain,
            sender=_parse_sender(data.get("sender") or {}),
            raw_message=str(data.get("raw_message") or ""),
        )

    if post_type == "notice":
        notice_type = str(data.get("notice_type") or "")
        if notice_type == "notify" and str(data.get("sub_type") or "") == "poke":
            return PokeEvent(
                post_type="notice", time=_to_int(data.get("time")),
                self_id=_to_int(data.get("self_id")), source=source, raw=data,
                notice_type="notify", sub_type="poke",
                user_id=_to_int(data.get("user_id")),
                group_id=_to_int(data.get("group_id")),
                target_id=_to_int(data.get("target_id")),
            )
        cls = EVENT_TYPES.get(notice_type)
        if cls is None:
            return NoticeEvent(
                post_type="notice", time=_to_int(data.get("time")),
                self_id=_to_int(data.get("self_id")), source=source, raw=data,
                notice_type=notice_type,
                user_id=_to_int(data.get("user_id")),
                group_id=_to_int(data.get("group_id")),
                operator_id=_to_int(data.get("operator_id")),
            )
        return cls(
            post_type="notice", time=_to_int(data.get("time")),
            self_id=_to_int(data.get("self_id")), source=source, raw=data,
            notice_type=notice_type,
            sub_type=str(data.get("sub_type") or ""),
            user_id=_to_int(data.get("user_id")),
            group_id=_to_int(data.get("group_id")),
            operator_id=_to_int(data.get("operator_id")),
            message_id=_to_int(data.get("message_id")),
            duration=_to_int(data.get("duration")),
        )

    if post_type == "request":
        cls = GroupRequestEvent if data.get("request_type") == "group" else FriendRequestEvent
        return cls(
            post_type="request", time=_to_int(data.get("time")),
            self_id=_to_int(data.get("self_id")), source=source, raw=data,
            request_type=str(data.get("request_type") or ""),
            sub_type=str(data.get("sub_type") or ""),
            user_id=_to_int(data.get("user_id")),
            group_id=_to_int(data.get("group_id")),
            comment=str(data.get("comment") or ""),
            flag=str(data.get("flag") or ""),
        )

    if post_type == "meta_event":
        meta_type = str(data.get("meta_event_type") or "")
        if meta_type == "heartbeat":
            status = data.get("status") or {}
            return HeartbeatEvent(
                post_type="meta_event", time=_to_int(data.get("time")),
                self_id=_to_int(data.get("self_id")), source=source, raw=data,
                meta_event_type="heartbeat", sub_type=str(data.get("sub_type") or ""),
                interval=_to_int(data.get("interval")),
                online=bool(status.get("online", True)),
            )
        return LifecycleEvent(
            post_type="meta_event", time=_to_int(data.get("time")),
            self_id=_to_int(data.get("self_id")), source=source, raw=data,
            meta_event_type=meta_type, sub_type=str(data.get("sub_type") or ""),
        )

    return None
