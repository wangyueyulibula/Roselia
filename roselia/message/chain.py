"""消息链：消息段的容器，负责 OneBot 数组/CQ 码双向解析。"""

from __future__ import annotations

import re
from typing import Any, Iterable, Iterator

from roselia.message.segment import (
    At, Image, Mface, Record, Reply, Segment, Text, Video, seg,
)

__all__ = ["MessageChain", "parse_cq", "escape_cq"]

_CQ_RE = re.compile(r"\[CQ:([a-zA-Z_]+)((?:,[^\]]*)?)\]")


def _unescape(value: str) -> str:
    return (
        value.replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def escape_cq(value: str) -> str:
    return (
        str(value).replace("&", "&amp;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace(",", "&#44;")
    )


def parse_cq(raw: str) -> list[Segment]:
    """把 CQ 码字符串解析成消息段列表。纯文本段落会被合并。"""
    if not raw:
        return []
    segments: list[Segment] = []
    cursor = 0
    for match in _CQ_RE.finditer(raw):
        if match.start() > cursor:
            chunk = _unescape(raw[cursor:match.start()])
            if chunk:
                segments.append(Text(chunk))
        seg_type = match.group(1)
        payload: dict[str, Any] = {}
        for pair in match.group(2).split(","):
            if not pair or "=" not in pair:
                continue
            key, _, value = pair.partition("=")
            payload[key.strip()] = _unescape(value)
        payload.pop("type", None)
        segments.append(Segment.from_dict({"type": seg_type, "data": payload}))
        cursor = match.end()
    if cursor < len(raw):
        tail = _unescape(raw[cursor:])
        if tail:
            segments.append(Text(tail))
    return segments


class MessageChain:
    """消息段列表。所有构造入口都会做一次规范化。"""

    __slots__ = ("_segments",)

    def __init__(self, segments: Iterable[Any] | Any | None = None) -> None:
        self._segments: list[Segment] = []
        if segments is None:
            return
        if isinstance(segments, MessageChain):
            self._segments = list(segments._segments)
        elif isinstance(segments, (str, bytes)):
            self._segments = parse_cq(segments.decode() if isinstance(segments, bytes) else segments)
        elif isinstance(segments, Segment):
            self._segments = [segments]
        else:
            for item in segments:
                self._segments.append(seg(item))

    # ------------------------------------------------------------ 构造
    @classmethod
    def from_onebot(cls, payload: Any) -> "MessageChain":
        """兼容三种入参：段数组 / CQ 字符串 / 单段。"""
        if payload is None:
            return cls()
        if isinstance(payload, str):
            return cls(parse_cq(payload))
        if isinstance(payload, dict):
            return cls([Segment.from_dict(payload)])
        if isinstance(payload, (list, tuple)):
            if payload and isinstance(payload[0], dict) and "type" in payload[0]:
                return cls([Segment.from_dict(item) for item in payload])
            return cls(payload)
        return cls()

    @classmethod
    def of(cls, *items: Any) -> "MessageChain":
        return cls(list(items))

    # ------------------------------------------------------------ 序列化
    def to_onebot(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self._segments]

    def to_text(self) -> str:
        return "".join(s.plain() for s in self._segments)

    def to_cq(self) -> str:
        out: list[str] = []
        for s in self._segments:
            if isinstance(s, Text):
                out.append(escape_cq(s.text))
                continue
            params = ",".join(f"{k}={escape_cq(str(v))}" for k, v in s.data.items())
            out.append(f"[CQ:{s.type}{',' + params if params else ''}]")
        return "".join(out)

    # ------------------------------------------------------------ 查询
    @property
    def text(self) -> str:
        return self.to_text()

    @property
    def images(self) -> list[Image]:
        return [s for s in self._segments if isinstance(s, Image)]

    @property
    def ats(self) -> list[At]:
        return [s for s in self._segments if isinstance(s, At)]

    @property
    def reply_id(self) -> Any:
        for s in self._segments:
            if isinstance(s, Reply):
                return s.data.get("id")
        return None

    def has(self, seg_type: type[Segment] | str) -> bool:
        name = seg_type if isinstance(seg_type, str) else seg_type.type
        return any(s.type == name for s in self._segments)

    def get(self, seg_type: type[Segment] | str) -> list[Segment]:
        name = seg_type if isinstance(seg_type, str) else seg_type.type
        return [s for s in self._segments if s.type == name]

    def first(self, seg_type: type[Segment] | str) -> Segment | None:
        name = seg_type if isinstance(seg_type, str) else seg_type.type
        for s in self._segments:
            if s.type == name:
                return s
        return None

    @property
    def image_urls(self) -> list[str]:
        urls: list[str] = []
        for img in self.images:
            url = img.data.get("url") or img.data.get("file") or ""
            if url:
                urls.append(str(url))
        return urls

    @property
    def has_media(self) -> bool:
        return any(isinstance(s, (Image, Mface, Record, Video)) for s in self._segments)

    def is_empty(self) -> bool:
        return not any(s.plain().strip() for s in self._segments)

    # ------------------------------------------------------------ 变换
    def append(self, item: Any) -> "MessageChain":
        self._segments.append(seg(item))
        return self

    def extend(self, items: Iterable[Any]) -> "MessageChain":
        for item in items:
            self.append(item)
        return self

    def prepend(self, item: Any) -> "MessageChain":
        self._segments.insert(0, seg(item))
        return self

    def without(self, *types: str) -> "MessageChain":
        drop = set(types)
        return MessageChain([s for s in self._segments if s.type not in drop])

    def only_text(self) -> str:
        return "".join(s.text for s in self._segments if isinstance(s, Text)).strip()

    def copy(self) -> "MessageChain":
        return MessageChain(self)

    def split(self, max_len: int) -> list["MessageChain"]:
        """按字符长度拆分纯文本链（遇到换行优先断开），用于模拟分段发送。"""
        text = self.to_text()
        if max_len <= 0 or len(text) <= max_len:
            return [self]
        chunks: list[str] = []
        rest = text
        while len(rest) > max_len:
            window = rest[:max_len]
            cut = max(window.rfind("\n"), window.rfind("。"), window.rfind("！"), window.rfind("？"))
            cut = cut + 1 if cut > max_len * 0.5 else max_len
            chunks.append(rest[:cut])
            rest = rest[cut:].lstrip("\n")
        if rest:
            chunks.append(rest)
        return [MessageChain([Text(c)]) for c in chunks]

    # ------------------------------------------------------------ 协议方法
    def __iter__(self) -> Iterator[Segment]:
        return iter(self._segments)

    def __len__(self) -> int:
        return len(self._segments)

    def __getitem__(self, index: Any) -> Any:
        return self._segments[index]

    def __bool__(self) -> bool:
        return bool(self._segments)

    def __add__(self, other: Any) -> "MessageChain":
        return MessageChain(list(self._segments) + list(MessageChain(other)._segments))

    def __radd__(self, other: Any) -> "MessageChain":
        return MessageChain(list(MessageChain(other)._segments) + list(self._segments))

    def __repr__(self) -> str:
        return f"MessageChain({self.to_text()!r})"

    def __str__(self) -> str:
        return self.to_text()
