"""集成测试：假协议 + 真插件，验证「收到消息 → 插件命中 → 发回消息」整条链路。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia.config import Config
from roselia.core.bot import Bot
from roselia.event.model import GroupMessageEvent, PrivateMessageEvent, Sender
from roselia.message.chain import MessageChain
from roselia.protocol.base import Protocol


class FakeProtocol(Protocol):
    """把 call() 全部记录下来，不真的发出去。"""

    name = "fake"

    def __init__(self, config, emit):
        super().__init__(config, emit)
        self.self_id = 999
        self.sent: list[dict] = []

    async def start(self):
        self._connected = True

    async def stop(self):
        self._connected = False

    async def call(self, action, **params):
        self.sent.append({"action": action, **params})
        return {"status": "ok", "retcode": 0, "data": {"message_id": len(self.sent)}}

    # -------------------------------------------------------------- 辅助
    def texts(self) -> list[str]:
        out = []
        for item in self.sent:
            if item["action"] not in ("send_group_msg", "send_private_msg"):
                continue
            chain = MessageChain.from_onebot(item.get("message") or [])
            out.append(chain.to_text())
        return out

    def last_text(self) -> str:
        texts = self.texts()
        return texts[-1] if texts else ""

    def clear(self):
        self.sent.clear()


def _make_event(text: str, *, group: bool = True, at_bot: bool = False,
                user_id: int = 200, nickname: str = "小明") -> GroupMessageEvent:
    segments = []
    if at_bot:
        segments.append({"type": "at", "data": {"qq": "999"}})
    segments.append({"type": "text", "data": {"text": text}})
    common = dict(
        post_type="message", time=1, self_id=999, source="fake",
        message_id=10, user_id=user_id, chain=MessageChain.from_onebot(segments),
        sender=Sender(user_id=user_id, nickname=nickname), raw_message=text,
    )
    if group:
        return GroupMessageEvent(group_id=123, message_type="group", **common)
    return PrivateMessageEvent(message_type="private", **common)


class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = Config(os.path.join(self.tmp.name, "roselia.yaml"), root=ROOT).load()
        config.set("memory.path", os.path.join(self.tmp.name, "test.db"), save=False)
        config.set("log.file", os.path.join(self.tmp.name, "test.log"), save=False)
        config.set("log.level", "WARNING", save=False)
        config.set("webui.enable", False, save=False)
        config.set("llm.api_key", "", save=False)
        config.set("plugins.dirs", ["roselia/builtin"], save=False)
        config.set("features.auto_reply.file", os.path.join(self.tmp.name, "replies.yaml"), save=False)
        config.set("features.rss.enable", False, save=False)
        config.set("scheduler.enable", False, save=False)
        config.set("bot.name", "小v", save=False)
        config.set("bot.master", [200], save=False)

        self.bot = Bot(config)
        self.protocol = FakeProtocol(config, self.bot._on_event)
        self.bot.protocol = self.protocol
        await self.bot.start()

    async def asyncTearDown(self):
        await self.bot.stop()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ 用例
    async def test_help(self):
        await self.bot.emit(_make_event("帮助"))
        text = self.protocol.last_text()
        self.assertIn("我是 小v", text)
        self.assertIn("天气", text)

    async def test_dice(self):
        await self.bot.emit(_make_event("骰子"))
        self.assertIn("🎲", self.protocol.last_text())

    async def test_tarot(self):
        await self.bot.emit(_make_event("塔罗"))
        self.assertIn("【", self.protocol.last_text())

    async def test_guess_number(self):
        await self.bot.emit(_make_event("猜数字"))
        self.assertIn("1-100", self.protocol.last_text())
        self.protocol.clear()
        await self.bot.emit(_make_event("50"))
        self.assertTrue(any(word in self.protocol.last_text() for word in ("大了", "小了", "对了")))

    async def test_set_city(self):
        await self.bot.emit(_make_event("设置城市 杭州"))
        self.assertIn("杭州", self.protocol.last_text())
        self.assertEqual(self.bot.memory.kv_get("city:200"), "杭州")

    async def test_auto_reply(self):
        await self.bot.emit(_make_event("加词 早安=早上好呀"))
        self.assertIn("记住了", self.protocol.last_text())
        self.protocol.clear()
        await self.bot.emit(_make_event("大家早安"))
        self.assertEqual(self.protocol.last_text(), "早上好呀")

    async def test_private_message(self):
        await self.bot.emit(_make_event("帮助", group=False))
        self.assertIn("我是 小v", self.protocol.last_text())

    async def test_chat_without_key(self):
        await self.bot.emit(_make_event("今天怎么样", at_bot=True))
        self.assertIn("api_key", self.protocol.last_text())

    async def test_reminder_created(self):
        self.bot.scheduler  # 调度器存在但未启动
        await self.bot.emit(_make_event("提醒 10分钟后 喝水"))
        self.assertIn("喝水", self.protocol.last_text())
        tasks = self.bot.scheduler.tasks()
        self.assertTrue(any("喝水" in t["name"] for t in tasks))

    async def test_blacklist(self):
        self.bot.memory.kv_set("blocked_users", [200])
        await self.bot.emit(_make_event("帮助"))
        self.assertEqual(self.protocol.last_text(), "")

    async def test_plugin_describe(self):
        names = self.bot.plugins.names()
        for expected in ("chat", "basic", "admin", "fun", "schedule", "system", "media", "feed"):
            self.assertIn(expected, names)

    async def test_tool_schema_registered(self):
        tool = self.bot.tools.get("get_weather")
        self.assertIsNotNone(tool)
        self.assertEqual(tool.parameters["required"], ["city"])

    async def test_status_command(self):
        await self.bot.emit(_make_event("状态"))
        text = self.protocol.last_text()
        self.assertIn("运行", text)
        self.assertIn("插件", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
