"""权限边界测试。

重点验证三件事：
1. 普通群员碰不到管理指令；
2. 群管理只能用在自己群里，换个群就失效；
3. 权限判断依赖事件里的 ``sender.role`` —— 这决定了「协议端是否可信」是
   整个权限模型的前提，测试里把这条假设显式写出来。
"""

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

    # ------------------------------------------------------------ 断言辅助
    def actions(self) -> list[str]:
        return [item["action"] for item in self.sent]

    def texts(self) -> list[str]:
        out = []
        for item in self.sent:
            if item["action"] not in ("send_group_msg", "send_private_msg"):
                continue
            out.append(MessageChain.from_onebot(item.get("message") or []).to_text())
        return out

    def last_text(self) -> str:
        texts = self.texts()
        return texts[-1] if texts else ""

    def clear(self):
        self.sent.clear()


def make_event(text: str, *, role: str = "member", group: bool = True,
               user_id: int = 200, group_id: int = 123,
               at: int | None = None) -> GroupMessageEvent | PrivateMessageEvent:
    segments = []
    if at:
        segments.append({"type": "at", "data": {"qq": str(at)}})
    segments.append({"type": "text", "data": {"text": " " + text}})

    common = dict(
        post_type="message", time=1, self_id=999, source="fake",
        message_id=10, user_id=user_id, chain=MessageChain.from_onebot(segments),
        sender=Sender(user_id=user_id, nickname="测试", role=role),
        raw_message=text,
    )
    if group:
        return GroupMessageEvent(group_id=group_id, message_type="group", **common)
    return PrivateMessageEvent(message_type="private", **common)


class PermissionTest(unittest.IsolatedAsyncioTestCase):
    MASTER = 100
    ADMIN = 101
    MEMBER = 200
    GROUP = 123

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = Config(os.path.join(self.tmp.name, "c.yaml"), root=ROOT).load()
        config.set("memory.path", os.path.join(self.tmp.name, "t.db"), save=False)
        config.set("log.file", os.path.join(self.tmp.name, "t.log"), save=False)
        config.set("log.level", "ERROR", save=False)
        config.set("webui.enable", False, save=False)
        config.set("scheduler.enable", False, save=False)
        config.set("features.rss.enable", False, save=False)
        config.set("features.auto_reply.file", os.path.join(self.tmp.name, "r.yaml"), save=False)
        config.set("bot.master", [self.MASTER], save=False)
        config.set("bot.admins", [self.ADMIN], save=False)

        self.bot = Bot(config)
        self.protocol = FakeProtocol(config, self.bot._on_event)
        self.bot.protocol = self.protocol
        await self.bot.start()

    async def asyncTearDown(self):
        await self.bot.stop()
        self.tmp.cleanup()

    # ------------------------------------------------------------ 基线：谁都不能乱来
    async def test_member_cannot_mute(self):
        await self.bot.emit(make_event("禁言", at=self.MEMBER))
        self.assertNotIn("set_group_ban", self.protocol.actions())
        self.assertIn("只有管理员", self.protocol.last_text())

    async def test_member_cannot_kick(self):
        await self.bot.emit(make_event("踢人", at=self.MEMBER))
        self.assertNotIn("set_group_kick", self.protocol.actions())

    async def test_member_cannot_set_welcome(self):
        await self.bot.emit(make_event("设置欢迎 欢迎新人"))
        self.assertEqual(self.bot.memory.kv_get(f"welcome:{self.GROUP}", ""), "")

    async def test_member_cannot_block(self):
        await self.bot.emit(make_event("拉黑", at=self.MEMBER))
        self.assertEqual(self.bot.memory.kv_get("blocked_users", []), [])

    async def test_member_cannot_reload_plugin(self):
        await self.bot.emit(make_event("重载 chat"))
        self.assertIn("只有主人", self.protocol.last_text())

    # ------------------------------------------------------------ 群管理：只在本群有效
    async def test_group_admin_can_mute(self):
        await self.bot.emit(make_event("禁言", role="admin", user_id=self.MEMBER,
                                       at=300))
        self.assertIn("set_group_ban", self.protocol.actions())
        ban = next(i for i in self.protocol.sent if i["action"] == "set_group_ban")
        self.assertEqual(ban["group_id"], self.GROUP)
        self.assertEqual(ban["user_id"], 300)

    async def test_owner_role_can_mute(self):
        await self.bot.emit(make_event("禁言", role="owner", at=300))
        self.assertIn("set_group_ban", self.protocol.actions())

    async def test_admin_role_case_insensitive(self):
        """部分协议端把 role 写成大写。"""
        await self.bot.emit(make_event("禁言", role="ADMIN", at=300))
        self.assertIn("set_group_ban", self.protocol.actions())

    async def test_group_admin_scope_is_per_group(self):
        """A 群的管理员在 B 群发指令，B 群事件里的 role 是 member，应当被拒。"""
        await self.bot.emit(make_event("禁言", role="member", user_id=self.MEMBER,
                                       group_id=999, at=300))
        self.assertNotIn("set_group_ban", self.protocol.actions())

    async def test_master_works_in_any_group(self):
        await self.bot.emit(make_event("禁言", role="member", user_id=self.MASTER,
                                       group_id=999, at=300))
        self.assertIn("set_group_ban", self.protocol.actions())

    # ------------------------------------------------------------ 私聊边界
    async def test_private_member_cannot_mute(self):
        await self.bot.emit(make_event("禁言", group=False, user_id=self.MEMBER, at=300))
        self.assertNotIn("set_group_ban", self.protocol.actions())

    async def test_private_master_mute_has_no_group(self):
        """主人私聊发禁言：没有群上下文，不应把 group_id=0 发给协议端。"""
        await self.bot.emit(make_event("禁言", group=False, user_id=self.MASTER, at=300))
        bans = [i for i in self.protocol.sent if i["action"] == "set_group_ban"]
        if bans:
            self.assertNotEqual(bans[0]["group_id"], 0,
                                "私聊里没有群上下文，不应调用 set_group_ban")

    # ------------------------------------------------------------ 目标解析
    async def test_target_is_at_user_not_sender(self):
        await self.bot.emit(make_event("禁言", role="admin", user_id=self.MEMBER, at=300))
        ban = next(i for i in self.protocol.sent if i["action"] == "set_group_ban")
        self.assertEqual(ban["user_id"], 300)

    async def test_member_cannot_mute_via_numeric_arg(self):
        """不带 @、直接写 QQ 号，普通成员也不能生效。"""
        await self.bot.emit(make_event("禁言 300 10m", user_id=self.MEMBER))
        self.assertNotIn("set_group_ban", self.protocol.actions())

    # ------------------------------------------------------------ 权限配置的健壮性
    async def test_master_with_whitespace(self):
        """配置里手滑打了空格，不应该失效。"""
        self.bot.config.set("bot.master", [" 100 "], save=False)
        self.assertTrue(self.bot.config.is_master(100),
                        "master 列表里的空白应当被忽略")

    async def test_master_as_scalar(self):
        """写成单个数字而不是列表也要能用。"""
        self.bot.config.set("bot.master", 100, save=False)
        self.assertTrue(self.bot.config.is_master(100))

    async def test_empty_master_matches_nobody(self):
        self.bot.config.set("bot.master", [], save=False)
        self.assertFalse(self.bot.config.is_master(0))
        self.assertFalse(self.bot.config.is_master(""))

    # ------------------------------------------------------------ 越级保护
    async def test_group_admin_cannot_mute_master(self):
        """群管理不能禁言主人。"""
        await self.bot.emit(make_event("禁言", role="admin", user_id=self.MEMBER,
                                       at=self.MASTER))
        self.assertNotIn("set_group_ban", self.protocol.actions())
        self.assertIn("权限比你高", self.protocol.last_text())

    async def test_group_admin_cannot_kick_admin(self):
        """群管理不能踢框架管理员（bot.admins 名单里的人）。"""
        await self.bot.emit(make_event("踢人", role="admin", user_id=self.MEMBER,
                                       at=self.ADMIN))
        self.assertNotIn("set_group_kick", self.protocol.actions())

    async def test_master_can_mute_group_admin(self):
        """主人不受越级保护限制。"""
        await self.bot.emit(make_event("禁言", role="member", user_id=self.MASTER,
                                       at=self.ADMIN))
        self.assertIn("set_group_ban", self.protocol.actions())

    async def test_admin_list_can_mute(self):
        """bot.admins 名单里的人（非群管理）也能用群管理指令。"""
        await self.bot.emit(make_event("禁言", role="member", user_id=self.ADMIN,
                                       at=300))
        self.assertIn("set_group_ban", self.protocol.actions())

    async def test_private_admin_mute_blocked(self):
        """管理员私聊发禁言同样要拦——没有群上下文。"""
        await self.bot.emit(make_event("禁言", group=False, user_id=self.ADMIN, at=300))
        self.assertNotIn("set_group_ban", self.protocol.actions())
        self.assertIn("要在群里用", self.protocol.last_text())

    async def test_member_never_reaches_need_group(self):
        """普通成员先撞权限闸门，提示的是「只有管理员」而不是「要在群里用」。"""
        await self.bot.emit(make_event("禁言", group=False, user_id=self.MEMBER, at=300))
        self.assertIn("只有管理员", self.protocol.last_text())

    # ------------------------------------------------------------ 信任边界
    async def test_role_in_payload_is_trusted(self):
        """把这条假设写成测试：role 来自协议端 payload，不做二次校验。

        也就是说，谁能往事件流里塞一条 ``role: "owner"`` 的伪造事件，
        谁就拥有群管权限。这是整个权限模型的前提。
        """
        await self.bot.emit(make_event("禁言", role="owner", user_id=999999, at=300))
        self.assertIn("set_group_ban", self.protocol.actions(),
                      "当前实现信任 payload 里的 role")


if __name__ == "__main__":
    unittest.main(verbosity=2)
