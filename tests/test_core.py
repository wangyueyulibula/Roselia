"""核心单元测试。只依赖标准库 unittest，直接 ``python -m unittest`` 就能跑。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia.config import Config, _deep_merge
from roselia.event.bus import Bus, Handler
from roselia.event.model import (
    GroupMessageEvent, MessageEvent, PrivateMessageEvent, Sender, build_event,
)
from roselia.llm.schema import schema_for_tool
from roselia.message.chain import MessageChain, escape_cq, parse_cq
from roselia.message.segment import At, Image, Text
from roselia.plugin.api import Plugin
from roselia.scheduler import next_cron_time, validate_cron


# --------------------------------------------------------------------------- #
# 消息
# --------------------------------------------------------------------------- #

class TestMessageChain(unittest.TestCase):
    def test_parse_plain(self):
        chain = MessageChain.from_onebot("你好呀")
        self.assertEqual(chain.to_text(), "你好呀")
        self.assertEqual(len(chain), 1)

    def test_parse_cq(self):
        chain = MessageChain.from_onebot("[CQ:at,qq=123] 在吗 [CQ:image,file=a.png,url=http://x/a.png]")
        self.assertEqual(len(chain), 3)
        self.assertIsInstance(chain[0], At)
        self.assertEqual(chain.only_text(), "在吗")
        self.assertEqual(chain.image_urls, ["http://x/a.png"])

    def test_parse_at_all(self):
        chain = MessageChain.from_onebot("[CQ:at,qq=all]")
        self.assertEqual(chain[0].data["qq"], 0)
        self.assertEqual(chain.to_text(), "@全体成员")

    def test_escape_roundtrip(self):
        original = "含 [方括号] 和,逗号 & 与号"
        chain = MessageChain([Text(original)])
        self.assertEqual(MessageChain.from_onebot(chain.to_cq()).to_text(), original)

    def test_escape_cq(self):
        self.assertEqual(escape_cq("a[b]c,d&e"), "a&#91;b&#93;c&#44;d&amp;e")

    def test_empty_cq(self):
        self.assertEqual(parse_cq(""), [])
        self.assertEqual(parse_cq("[CQ:face,id=1]")[0].type, "face")

    def test_to_onebot_list(self):
        chain = MessageChain([Text("hi"), Image(url="http://a/b.png")])
        payload = chain.to_onebot()
        self.assertEqual(payload[0], {"type": "text", "data": {"text": "hi"}})
        self.assertEqual(payload[1]["type"], "image")

    def test_split(self):
        chain = MessageChain([Text("一二三四五六七八九十" * 5)])
        chunks = chain.split(20)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(c.to_text() for c in chunks), chain.to_text())

    def test_from_list_dicts(self):
        chain = MessageChain.from_onebot([{"type": "text", "data": {"text": "abc"}}])
        self.assertEqual(chain.to_text(), "abc")

    def test_add(self):
        merged = MessageChain([Text("a")]) + MessageChain([Text("b")])
        self.assertEqual(merged.to_text(), "ab")


# --------------------------------------------------------------------------- #
# 事件
# --------------------------------------------------------------------------- #

class TestEvents(unittest.TestCase):
    def test_group_event(self):
        event = build_event({
            "post_type": "message", "message_type": "group", "group_id": 100,
            "user_id": 200, "message_id": 3, "self_id": 999, "time": 1,
            "message": [{"type": "text", "data": {"text": "hi"}}],
            "sender": {"user_id": 200, "nickname": "小明", "card": "小明"},
        })
        self.assertIsInstance(event, GroupMessageEvent)
        self.assertTrue(event.is_group)
        self.assertEqual(event.scope, "group:100")
        self.assertEqual(event.pure_text, "hi")
        self.assertEqual(event.nickname, "小明")

    def test_private_event(self):
        event = build_event({
            "post_type": "message", "message_type": "private",
            "user_id": 200, "message_id": 4, "self_id": 999, "time": 1,
            "message": "hello", "sender": {"user_id": 200},
        })
        self.assertIsInstance(event, PrivateMessageEvent)
        self.assertEqual(event.scope, "private:200")

    def test_unknown(self):
        self.assertIsNone(build_event({"post_type": "weird"}))

    def test_mentions(self):
        event = build_event({
            "post_type": "message", "message_type": "group", "group_id": 1,
            "user_id": 2, "message_id": 5, "self_id": 3, "time": 1,
            "message": [{"type": "at", "data": {"qq": "3"}},
                        {"type": "text", "data": {"text": " 你好"}}],
            "sender": {"user_id": 2},
        })
        self.assertTrue(event.mentions(3))
        self.assertTrue(event.mentions_all() is False)


# --------------------------------------------------------------------------- #
# 总线
# --------------------------------------------------------------------------- #

class TestBus(unittest.TestCase):
    def test_priority_and_stop(self):
        bus = Bus()
        calls = []

        class Ctx:
            def __init__(self):
                self.event = PrivateMessageEvent(user_id=1)
                self.handled = False

        async def low(ctx):
            calls.append("low")

        async def high(ctx):
            calls.append("high")
            return True

        bus.on(MessageEvent, low, priority=0)
        bus.on(MessageEvent, high, priority=10)
        asyncio.run(bus.dispatch(Ctx()))
        self.assertEqual(calls, ["high"])

    def test_continue_when_false(self):
        bus = Bus()
        calls = []

        class Ctx:
            def __init__(self):
                self.event = PrivateMessageEvent(user_id=1)
                self.handled = False

        async def a(ctx):
            calls.append("a")

        async def b(ctx):
            calls.append("b")

        bus.on(MessageEvent, a, priority=10)
        bus.on(MessageEvent, b, priority=0)
        asyncio.run(bus.dispatch(Ctx()))
        self.assertEqual(calls, ["a", "b"])

    def test_middleware_drop(self):
        bus = Bus()
        calls = []

        class Ctx:
            def __init__(self):
                self.event = PrivateMessageEvent(user_id=1)
                self.handled = False

        async def handler(ctx):
            calls.append("x")

        bus.on(MessageEvent, handler)
        bus.middleware(lambda event: False)
        asyncio.run(bus.dispatch(Ctx()))
        self.assertEqual(calls, [])

    def test_error_isolated(self):
        bus = Bus()

        class Ctx:
            def __init__(self):
                self.event = PrivateMessageEvent(user_id=1)
                self.handled = False

        async def boom(ctx):
            raise RuntimeError("x")

        async def ok(ctx):
            return True

        bus.on(MessageEvent, boom, priority=10)
        bus.on(MessageEvent, ok, priority=0)
        asyncio.run(bus.dispatch(Ctx()))
        self.assertEqual(bus.stats["errors"], 1)


# --------------------------------------------------------------------------- #
# 插件
# --------------------------------------------------------------------------- #

class TestPlugin(unittest.TestCase):
    def _plugin(self):
        plugin = Plugin("t", "测试")

        @plugin.command("天气")
        async def weather(ctx):
            return True

        return plugin

    def _ctx(self, text):
        class Ctx:
            def __init__(self):
                self.pure_text = text
                self.text = text
                self.command = ""
                self.args = ""
        return Ctx()

    def test_command_exact(self):
        plugin = self._plugin()
        rule = plugin._handlers[0].rule
        ctx = self._ctx("天气")
        self.assertTrue(rule(ctx))
        self.assertEqual(ctx.command, "天气")
        self.assertEqual(ctx.args, "")

    def test_command_with_args(self):
        plugin = self._plugin()
        rule = plugin._handlers[0].rule
        ctx = self._ctx("天气 北京")
        self.assertTrue(rule(ctx))
        self.assertEqual(ctx.args, "北京")

    def test_command_with_prefix(self):
        plugin = self._plugin()
        rule = plugin._handlers[0].rule
        ctx = self._ctx("/天气 上海")
        self.assertTrue(rule(ctx))
        self.assertEqual(ctx.args, "上海")

    def test_command_no_match(self):
        plugin = self._plugin()
        rule = plugin._handlers[0].rule
        self.assertFalse(rule(self._ctx("今天天气不错")))

    def test_commands_indexed(self):
        plugin = self._plugin()
        self.assertIn("天气", [name for name, _ in plugin.commands])


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

class TestSchema(unittest.TestCase):
    def test_basic(self):
        async def tool(ctx, city: str, days: int = 3):
            """查天气
            city: 城市名"""
            return ""

        schema = schema_for_tool(tool)
        self.assertEqual(schema["name"], "tool")
        self.assertEqual(schema["parameters"]["properties"]["city"]["type"], "string")
        self.assertEqual(schema["parameters"]["properties"]["city"]["description"], "城市名")
        self.assertNotIn("ctx", schema["parameters"]["properties"])
        self.assertEqual(schema["parameters"]["required"], ["city"])

    def test_optional(self):
        async def tool(a: str, b: str | None = None):
            """测试"""
            return ""

        schema = schema_for_tool(tool)
        self.assertEqual(schema["parameters"]["required"], ["a"])

    def test_list(self):
        async def tool(tags: list[str]):
            """测试"""
            return ""

        schema = schema_for_tool(tool)
        self.assertEqual(schema["parameters"]["properties"]["tags"]["type"], "array")


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

class TestConfig(unittest.TestCase):
    def test_deep_merge(self):
        merged = _deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"b": 9}})
        self.assertEqual(merged["a"], {"b": 9, "c": 2})

    def test_get_and_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(os.path.join(tmp, "c.yaml"), root=tmp).load()
            self.assertEqual(config.get("llm.provider"), "openai")
            config.set("bot.name", "测试")
            self.assertEqual(config.get("bot.name"), "测试")
            self.assertTrue(os.path.exists(os.path.join(tmp, "c.yaml")))

    def test_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(os.path.join(tmp, "c.yaml"), root=tmp).load()
            config.set("bot.master", [123], save=False)
            self.assertTrue(config.is_master(123))
            self.assertTrue(config.is_master("123"))
            self.assertFalse(config.is_master(456))


# --------------------------------------------------------------------------- #
# 调度
# --------------------------------------------------------------------------- #

class TestScheduler(unittest.TestCase):
    def test_validate(self):
        self.assertTrue(validate_cron("0 9 * * *"))
        self.assertTrue(validate_cron("*/5 * * * *"))
        self.assertFalse(validate_cron("0 9 *"))

    def test_next_run(self):
        stamp = next_cron_time("0 9 * * *")
        self.assertGreater(stamp, 0)

    def test_field_range(self):
        from roselia.scheduler import _parse_field
        self.assertEqual(_parse_field("*/15", 0, 59), {0, 15, 30, 45})
        self.assertEqual(_parse_field("1-3", 0, 59), {1, 2, 3})
        self.assertEqual(_parse_field("5", 0, 59), {5})


# --------------------------------------------------------------------------- #
# 记忆
# --------------------------------------------------------------------------- #

class TestMemory(unittest.TestCase):
    def setUp(self):
        from roselia.memory import Memory
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Config(os.path.join(self.tmp.name, "c.yaml"), root=self.tmp.name).load()
        self.config.set("memory.path", os.path.join(self.tmp.name, "test.db"), save=False)
        self.memory = Memory(self.config)

    def tearDown(self):
        asyncio.run(self.memory.close())
        self.tmp.cleanup()

    def test_messages(self):
        asyncio.run(self.memory.open())
        self.memory.add_message("group:1", "你好", role="user", user_id=2, name="小明")
        self.memory.add_message("group:1", "你好呀", role="assistant")
        rows = self.memory.history("group:1")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["content"], "你好")

    def test_facts(self):
        asyncio.run(self.memory.open())
        self.memory.add_fact(2, "养了一只猫")
        self.memory.add_fact(2, "住在杭州")
        self.assertEqual(len(self.memory.facts(2)), 2)
        self.assertEqual(self.memory.clear_facts(2), 2)
        self.assertEqual(self.memory.facts(2), [])

    def test_search(self):
        asyncio.run(self.memory.open())
        self.memory.add_message("group:1", "我昨天去爬山了，风景很好", role="user", user_id=2)
        hits = self.memory.search("爬山")
        self.assertTrue(hits)

    def test_kv(self):
        asyncio.run(self.memory.open())
        self.memory.kv_set("k", {"a": 1})
        self.assertEqual(self.memory.kv_get("k"), {"a": 1})

    def test_clear(self):
        asyncio.run(self.memory.open())
        self.memory.add_message("group:1", "x")
        self.assertEqual(self.memory.clear_scope("group:1"), 1)
        self.assertEqual(self.memory.history("group:1"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
