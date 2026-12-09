"""消息段。

用 pydantic 建模的话，每个字段都要过一次校验、序列化还要走 TypeAdapter，
换来的是类型安全；代价是启动慢、依赖重、以及一堆 ``OnlySend`` 元数据技巧。

这里换成极简的 dict 容器：``{"type": ..., "data": {...}}`` 是 OneBot 的原生形态，
我们只在外面包一层类做构造与类型判定，序列化近乎零成本。
"""

from __future__ import annotations

import base64
import os
from typing import Any, ClassVar

__all__ = [
    "Segment", "Text", "Image", "At", "Face", "Reply", "Record", "Video",
    "File", "Json", "Xml", "Forward", "Node", "Poke", "Dice", "Rps", "Shake",
    "Music", "Share", "Contact", "Markdown", "Mface", "Anonymous", "Location",
    "SEGMENT_TYPES", "seg",
]

# 纯文本场景下的占位符
PLACEHOLDER: dict[str, str] = {
    "image": "[图片]",
    "mface": "[表情]",
    "face": "[表情]",
    "record": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "forward": "[聊天记录]",
    "node": "[聊天记录]",
    "json": "[卡片]",
    "xml": "[卡片]",
    "markdown": "[卡片]",
    "poke": "[戳一戳]",
    "music": "[音乐]",
    "share": "[链接]",
    "contact": "[名片]",
    "location": "[位置]",
    "anonymous": "",
    "reply": "",
    "dice": "[骰子]",
    "rps": "[猜拳]",
    "shake": "[窗口抖动]",
}


class Segment:
    """消息段基类。子类只需声明 ``type``。"""

    type: ClassVar[str] = "text"

    def __init__(self, **data: Any) -> None:
        self.data: dict[str, Any] = {k: v for k, v in data.items() if v is not None}

    # ------------------------------------------------------------ 序列化
    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "data": self.data}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Segment":
        seg_type = str(raw.get("type", "text"))
        data = raw.get("data") or {}
        target = SEGMENT_TYPES.get(seg_type)
        if target is None:
            inst = Segment(**data)
            inst.type = seg_type  # type: ignore[misc]
            return inst
        return target(**data)

    # ------------------------------------------------------------ 展示
    def plain(self) -> str:
        """在纯文本上下文中代表自己。"""
        if self.type == "text":
            return str(self.data.get("text", ""))
        if self.type == "at":
            qq = str(self.data.get("qq", ""))
            if qq in ("all", "0"):
                return "@全体成员"
            return f"@{self.data.get('name') or qq}"
        return PLACEHOLDER.get(self.type, f"[{self.type}]")

    def __getattr__(self, name: str) -> Any:
        # 让 seg.file / seg.text / seg.url 这类访问直接落到 data 上
        try:
            return self.__dict__["data"][name]
        except KeyError:
            raise AttributeError(name) from None

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, Segment) and self.to_dict() == other.to_dict()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.data})"


# --------------------------------------------------------------------------- #
# 具体类型
# --------------------------------------------------------------------------- #

class Text(Segment):
    type = "text"

    def __init__(self, text: str) -> None:
        super().__init__(text=str(text))

    @property
    def text(self) -> str:
        return str(self.data.get("text", ""))


def _localize(target: str) -> str:
    """把本地路径转成 ``file://``。

    只在「确实是本地路径」时转换：CQ 码里的 ``file=xxx.jpg`` 是协议端的
    文件标识，不是磁盘路径，硬转成绝对路径会指到一个不存在的地方。
    """
    target = str(target)
    if not target or target.startswith(("http://", "https://", "file://", "base64://")):
        return target
    if os.path.isabs(target):
        return f"file://{target.replace(chr(92), '/')}"
    if os.path.exists(target):
        return f"file://{os.path.abspath(target).replace(chr(92), '/')}"
    return target


class Image(Segment):
    type = "image"

    def __init__(self, file: str | None = None, url: str | None = None,
                 sub_type: int | None = None, summary: str | None = None,
                 path: str | None = None, **_extra: Any) -> None:
        target = _localize(file or path or url or "")
        super().__init__(file=target, url=url or target, sub_type=sub_type, summary=summary)

    @classmethod
    def from_bytes(cls, data: bytes, mime: str = "image/png") -> "Image":
        return cls(file="base64://" + base64.b64encode(data).decode())

    @classmethod
    def from_file(cls, path: str) -> "Image":
        with open(path, "rb") as fp:
            data = fp.read()
        ext = os.path.splitext(path)[1].lower().lstrip(".") or "png"
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
        return cls.from_bytes(data, mime)


class At(Segment):
    type = "at"

    def __init__(self, qq: int | str, name: str | None = None) -> None:
        super().__init__(qq=0 if str(qq) == "all" else qq, name=name)


class Face(Segment):
    type = "face"

    def __init__(self, id: int | str) -> None:
        super().__init__(id=str(id))


class Reply(Segment):
    type = "reply"

    def __init__(self, id: int | str) -> None:
        super().__init__(id=id)


class Record(Segment):
    type = "record"

    def __init__(self, file: str, url: str | None = None) -> None:
        super().__init__(file=_localize(file), url=url)


class Video(Segment):
    type = "video"

    def __init__(self, file: str, url: str | None = None) -> None:
        super().__init__(file=_localize(file), url=url)


class File(Segment):
    type = "file"

    def __init__(self, file: str, name: str | None = None) -> None:
        super().__init__(file=_localize(file), name=name or os.path.basename(str(file)))


class Json(Segment):
    type = "json"

    def __init__(self, data: str) -> None:
        super().__init__(data=data)


class Xml(Segment):
    type = "xml"

    def __init__(self, data: str) -> None:
        super().__init__(data=data)


class Forward(Segment):
    type = "forward"

    def __init__(self, id: str) -> None:
        super().__init__(id=id)


class Node(Segment):
    """合并转发节点。content 可以是字符串或消息链。"""

    type = "node"

    def __init__(self, content: Any, user_id: int | str = "0", nickname: str = "") -> None:
        if isinstance(content, (list, tuple)):
            payload = [c.to_dict() if isinstance(c, Segment) else c for c in content]
        else:
            payload = content
        super().__init__(content=payload, user_id=str(user_id), nickname=nickname)


class Poke(Segment):
    type = "poke"

    def __init__(self, id: int | str, type: int | str = 1) -> None:
        super().__init__(id=str(id), type=str(type))


class Dice(Segment):
    type = "dice"


class Rps(Segment):
    type = "rps"


class Shake(Segment):
    type = "shake"


class Music(Segment):
    type = "music"

    def __init__(self, id: int | str, type: str = "163") -> None:
        super().__init__(id=str(id), type=type)


class Share(Segment):
    type = "share"

    def __init__(self, url: str, title: str = "", content: str = "", image: str = "") -> None:
        super().__init__(url=url, title=title, content=content, image=image)


class Contact(Segment):
    type = "contact"

    def __init__(self, type: str, id: int | str) -> None:
        super().__init__(type=type, id=str(id))


class Markdown(Segment):
    type = "markdown"

    def __init__(self, content: str) -> None:
        super().__init__(content=content)


class Mface(Segment):
    type = "mface"

    def __init__(self, summary: str = "", url: str = "", emoji_id: str = "",
                 emoji_package_id: int | str = 0, key: str = "") -> None:
        super().__init__(summary=summary, url=url, emoji_id=emoji_id,
                         emoji_package_id=emoji_package_id, key=key)


class Anonymous(Segment):
    type = "anonymous"

    def __init__(self, ignore: bool | None = None) -> None:
        super().__init__(ignore=ignore)


class Location(Segment):
    type = "location"

    def __init__(self, lat: str, lon: str, title: str = "", content: str = "") -> None:
        super().__init__(lat=lat, lon=lon, title=title, content=content)


SEGMENT_TYPES: dict[str, type[Segment]] = {
    "text": Text, "image": Image, "at": At, "face": Face, "reply": Reply,
    "record": Record, "video": Video, "file": File, "json": Json, "xml": Xml,
    "forward": Forward, "node": Node, "poke": Poke, "dice": Dice, "rps": Rps,
    "shake": Shake, "music": Music, "share": Share, "contact": Contact,
    "markdown": Markdown, "mface": Mface, "anonymous": Anonymous, "location": Location,
}


def seg(value: Any) -> Segment:
    """把常见输入（str / dict / Segment）统一成 Segment。"""
    if isinstance(value, Segment):
        return value
    if isinstance(value, str):
        return Text(value)
    if isinstance(value, dict):
        return Segment.from_dict(value)
    raise TypeError(f"无法转换为消息段：{type(value)!r}")
