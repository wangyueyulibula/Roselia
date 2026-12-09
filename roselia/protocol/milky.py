"""Milky (1.3) 协议适配。

Milky 与 OneBot 的差异集中在一处：消息段是 ``{"type": x, "data": {...}}``
但字段名不同（mention / mention_all / message_seq / uri），事件则是
``{"event_type": ..., "data": {...}}`` 的包封格式。

策略：入口处把 Milky 段转成 Roselia 的消息链，出口处再转回去。
上层业务永远只看见一种消息模型，不需要知道对面是哪个协议。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import aiohttp

from roselia.event.model import (
    Event, GroupBanEvent, GroupDecreaseEvent, GroupIncreaseEvent,
    GroupMessageEvent, LifecycleEvent, PokeEvent, PrivateMessageEvent,
    Sender,
)
from roselia.log import get_logger
from roselia.message.chain import MessageChain
from roselia.message.segment import At, Face, Image, Record, Reply, Text, Video
from roselia.protocol.base import EmitFn, Protocol, ProtocolError

log = get_logger("milky")


# --------------------------------------------------------------------------- #
# 段转换
# --------------------------------------------------------------------------- #

def to_milky_segments(chain: MessageChain) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in chain:
        if isinstance(item, Text):
            out.append({"type": "text", "data": {"text": item.text}})
        elif isinstance(item, At):
            qq = str(item.data.get("qq", ""))
            if qq in ("0", "all"):
                out.append({"type": "mention_all", "data": {}})
            else:
                out.append({"type": "mention", "data": {"user_id": int(qq)}})
        elif isinstance(item, Face):
            out.append({"type": "face", "data": {"face_id": str(item.data.get("id", "0"))}})
        elif isinstance(item, (Image, Video)):
            uri = item.data.get("file") or item.data.get("url") or ""
            out.append({"type": "video" if isinstance(item, Video) else "image",
                        "data": {"uri": uri}})
        elif isinstance(item, Record):
            out.append({"type": "record", "data": {"uri": item.data.get("file", "")}})
        elif isinstance(item, Reply):
            out.append({"type": "reply", "data": {"message_seq": int(item.data.get("id", 0) or 0)}})
        else:
            out.append({"type": "text", "data": {"text": item.plain()}})
    return out


def from_milky_segments(segments: list[dict[str, Any]]) -> MessageChain:
    chain = MessageChain()
    for raw in segments or []:
        seg_type = str(raw.get("type", "text"))
        data = raw.get("data") or {}
        if seg_type == "text":
            chain.append(Text(str(data.get("text", ""))))
        elif seg_type == "mention":
            chain.append(At(data.get("user_id", 0)))
        elif seg_type == "mention_all":
            chain.append(At("all"))
        elif seg_type == "face":
            chain.append(Face(data.get("face_id", "0")))
        elif seg_type in ("image", "market_face"):
            uri = data.get("temp_url") or data.get("uri") or ""
            if seg_type == "market_face":
                chain.append(Text("[表情]"))
            else:
                chain.append(Image(file=uri, url=uri, summary=data.get("summary")))
        elif seg_type == "record":
            uri = data.get("temp_url") or data.get("uri") or ""
            chain.append(Record(file=uri, url=uri))
        elif seg_type == "video":
            uri = data.get("temp_url") or data.get("uri") or ""
            chain.append(Video(file=uri, url=uri))
        elif seg_type == "reply":
            chain.append(Reply(data.get("message_seq", 0)))
        elif seg_type == "forward":
            chain.append(Text("[聊天记录]"))
        else:
            chain.append(Text(f"[{seg_type}]"))
    return chain


# --------------------------------------------------------------------------- #
# 适配器
# --------------------------------------------------------------------------- #

class Milky(Protocol):
    name = "milky"

    def __init__(self, config: Any, emit: EmitFn) -> None:
        super().__init__(config, emit)
        cfg = config.get("protocol.milky", {}) or {}
        self.api_url = str(cfg.get("api_url", "http://127.0.0.1:3001")).rstrip("/")
        if not self.api_url.endswith("/api"):
            self.api_url += "/api"
        self.event_ws_url = str(cfg.get("event_ws_url", "ws://127.0.0.1:3001/event"))
        self.token = str(cfg.get("access_token", "") or "")
        self.timeout = float(cfg.get("timeout", 60))

        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._closing = False

    async def start(self) -> None:
        self._closing = False
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout + 10))
        self._task = asyncio.create_task(self._run(), name="milky-event-loop")

    async def stop(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._connected = False

    # ------------------------------------------------------------------ 事件
    async def _run(self) -> None:
        backoff = 2.0
        while not self._closing:
            try:
                log.info("正在连接 Milky 事件流：%s", self.event_ws_url)
                assert self._session is not None
                headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                async with self._session.ws_connect(
                    self.event_ws_url, headers=headers, heartbeat=30, max_msg_size=0
                ) as ws:
                    self._connected = True
                    backoff = 2.0
                    log.info("Milky 事件流已连接")
                    async for message in ws:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_event(message.data)
                        elif message.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Milky 连接中断：%s", exc)
            finally:
                self._connected = False
            if self._closing:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.8, 30)

    async def _handle_event(self, raw: str) -> None:
        import json

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return
        event_type = str(payload.get("event_type") or "")
        data = payload.get("data") or {}

        if event_type == "message_receive":
            event = self._build_message_event(data)
            if event is not None:
                await self._emit(event)
            return

        if event_type in ("group_message_recall", "friend_message_recall"):
            return  # 暂不细分，业务侧用 OneBot 事件即可

        if event_type in ("group_member_increase", "group_member_decrease"):
            cls = GroupIncreaseEvent if event_type == "group_member_increase" else GroupDecreaseEvent
            await self._emit(cls(
                post_type="notice", time=int(data.get("time") or time.time()),
                self_id=self.self_id, source="milky",
                notice_type="group_increase" if cls is GroupIncreaseEvent else "group_decrease",
                user_id=int(data.get("user_id", 0)),
                group_id=int(data.get("group_id", 0)),
                operator_id=int(data.get("operator_id", 0)),
            ))
            return

        if event_type == "group_member_mute":
            await self._emit(GroupBanEvent(
                post_type="notice", time=int(data.get("time") or time.time()),
                self_id=self.self_id, source="milky",
                notice_type="group_ban",
                user_id=int(data.get("user_id", 0)),
                group_id=int(data.get("group_id", 0)),
                operator_id=int(data.get("operator_id", 0)),
                duration=int(data.get("duration", 0)),
                sub_type="ban" if int(data.get("duration", 0)) > 0 else "lift_ban",
            ))
            return

        if event_type in ("group_nudge", "friend_nudge"):
            await self._emit(PokeEvent(
                post_type="notice", time=int(data.get("time") or time.time()),
                self_id=self.self_id, source="milky",
                notice_type="notify", sub_type="poke",
                user_id=int(data.get("sender_id", 0)),
                group_id=int(data.get("group_id", 0)),
                target_id=int(data.get("target_id", 0)),
            ))

    def _build_message_event(self, data: dict[str, Any]) -> Event | None:
        scene = str(data.get("message_scene") or "group")
        peer = int(data.get("peer_id") or data.get("group_id") or data.get("sender_id") or 0)
        chain = from_milky_segments(data.get("segments") or [])
        sender_id = int(data.get("sender_id") or 0)
        if sender_id and sender_id == self.self_id:
            return None

        common = dict(
            post_type="message",
            time=int(data.get("time") or time.time()),
            self_id=self.self_id,
            source="milky",
            raw=data,
            message_id=int(data.get("message_seq") or 0),
            user_id=sender_id,
            chain=chain,
            sender=Sender(
                user_id=sender_id,
                nickname=str(data.get("sender_name") or ""),
                # Milky 的实现差异较大，有的会带 role / sender_role，有的不带。
                # 不带时只能退化成 member —— 群管权限在该协议下不可用。
                role=str(data.get("role") or data.get("sender_role") or "member"),
            ),
            sub_type="normal",
        )
        if scene == "group":
            return GroupMessageEvent(group_id=peer, message_type="group", **common)
        return PrivateMessageEvent(message_type="private", **common)

    # ------------------------------------------------------------------ 发送
    async def call(self, action: str, **params: Any) -> dict[str, Any]:
        endpoint = {
            "send_group_msg": "send_group_message",
            "send_private_msg": "send_private_message",
            "delete_msg": "recall_group_message",
        }.get(action, action)
        if "message_id" in params and "message_seq" not in params:
            params["message_seq"] = params.pop("message_id")

        # OneBot 风格的消息数组 → Milky 段
        if "message" in params and isinstance(params["message"], (list, MessageChain)):
            chain = params["message"]
            if not isinstance(chain, MessageChain):
                chain = MessageChain.from_onebot(chain)
            params["message"] = to_milky_segments(chain)

        assert self._session is not None, "协议未启动"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        url = f"{self.api_url}/{endpoint}"
        try:
            async with self._session.post(url, json=params, headers=headers) as resp:
                if resp.status >= 400:
                    raise ProtocolError(action, f"HTTP {resp.status}")
                result = await resp.json(content_type=None)
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(action, f"请求失败：{exc}") from exc

        if str(result.get("status", "ok")) not in ("ok", "success"):
            raise ProtocolError(action, str(result.get("message") or "调用失败"), result.get("retcode"))
        return result

    async def call_data(self, action: str, **params: Any) -> Any:
        return (await self.call(action, **params)).get("data")


__all__ = ["Milky", "to_milky_segments", "from_milky_segments"]
