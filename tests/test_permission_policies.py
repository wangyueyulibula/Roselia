"""组合权限策略与整数等级的边界测试。"""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia import (
    ADMIN, EVERYONE, GROUP, GROUP_ADMIN, LEVEL, MASTER, PRIVATE,
    FROM_USERS, IN_GROUPS,
)
from roselia.core.permission import set_user_level, user_level


class FakeBot:
    def __init__(self, master, admins, levels=None):
        class Config:
            def is_master(self, uid):
                return uid in master

            def is_admin(self, uid):
                return uid in master or uid in admins

        class Memory:
            def __init__(self):
                self.kv = dict(levels or {})

            def kv_get(self, key, default=None):
                return self.kv.get(key, default)

            def kv_set(self, key, value):
                self.kv[key] = value

        self.config = Config()
        self.memory = Memory()


class FakeSender:
    def __init__(self, is_admin=False):
        self.is_admin = is_admin


class FakeCtx:
    """直接用真实的 Context，喂一个最小事件对象。"""

    def __init__(self, bot, uid, *, group=0, role_admin=False):
        from roselia.core.context import Context

        class E:
            user_id = uid
            group_id = group
            is_group = bool(group)
            sender = FakeSender(role_admin)
            message_id = 0

        self._ctx = Context(bot, E())
        self.bot = bot
        self.user_id = uid
        self.group_id = group
        self.is_group = bool(group)

    @property
    def is_master(self):
        return self._ctx.is_master

    @property
    def is_admin(self):
        return self._ctx.is_admin

    @property
    def is_group_admin(self):
        return self._ctx.is_group_admin

    @property
    def level(self):
        return self._ctx.level

    def check(self, perm):
        return self._ctx.check(perm)


class PermissionPolicyTest(unittest.TestCase):
    def setUp(self):
        self.bot = FakeBot(master={100}, admins={101},
                           levels={"perm:level:200": 50})

    def ctx(self, uid, **kw):
        return FakeCtx(self.bot, uid, **kw)

    # ------------------------------------------------------------ 内置策略
    def test_everyone(self):
        self.assertTrue(EVERYONE(self.ctx(999)))

    def test_master_only(self):
        self.assertTrue(MASTER(self.ctx(100)))
        self.assertFalse(MASTER(self.ctx(101)))

    def test_admin_includes_master(self):
        self.assertTrue(ADMIN(self.ctx(100)))
        self.assertTrue(ADMIN(self.ctx(101)))
        self.assertFalse(ADMIN(self.ctx(200)))

    def test_group_admin_requires_group(self):
        self.assertTrue(GROUP_ADMIN(self.ctx(200, group=123, role_admin=True)))
        self.assertFalse(GROUP_ADMIN(self.ctx(200, group=0, role_admin=True)))

    def test_scope_strategies(self):
        self.assertTrue(GROUP(self.ctx(200, group=123)))
        self.assertTrue(PRIVATE(self.ctx(200)))
        self.assertFalse(GROUP(self.ctx(200)))

    # ------------------------------------------------------------ 组合
    def test_or_combination(self):
        perm = MASTER | FROM_USERS(200)
        self.assertTrue(perm(self.ctx(100)))
        self.assertTrue(perm(self.ctx(200)))
        self.assertFalse(perm(self.ctx(201)))

    def test_and_combination(self):
        perm = ADMIN & IN_GROUPS(123)
        self.assertTrue(perm(self.ctx(101, group=123)))
        self.assertFalse(perm(self.ctx(101, group=456)))
        self.assertFalse(perm(self.ctx(200, group=123)))

    def test_invert(self):
        perm = ~MASTER
        self.assertFalse(perm(self.ctx(100)))
        self.assertTrue(perm(self.ctx(200)))

    def test_nested_combination(self):
        perm = (MASTER | ADMIN) & GROUP
        self.assertTrue(perm(self.ctx(100, group=123)))
        self.assertFalse(perm(self.ctx(100, group=0)))
        self.assertFalse(perm(self.ctx(200, group=123)))

    # ------------------------------------------------------------ 整数等级
    def test_level_hierarchy(self):
        self.assertEqual(user_level(self.bot, 100), 999)
        self.assertEqual(user_level(self.bot, 101), 100)
        self.assertEqual(user_level(self.bot, 200), 50)
        self.assertEqual(user_level(self.bot, 999), 0)

    def test_level_permission(self):
        perm = LEVEL(50)
        self.assertTrue(perm(self.ctx(200)))   # 自定义 50
        self.assertTrue(perm(self.ctx(101)))   # admin 100
        self.assertFalse(perm(self.ctx(999)))  # 默认 0

    def test_set_level_clamped(self):
        self.assertEqual(set_user_level(self.bot, 555, 500), 99)
        self.assertEqual(set_user_level(self.bot, 555, -3), 0)
        self.assertEqual(user_level(self.bot, 555), 0)

    def test_set_level_does_not_change_master(self):
        set_user_level(self.bot, 100, 1)
        self.assertEqual(user_level(self.bot, 100), 999)

    # ------------------------------------------------------------ ctx.check
    def test_check_accepts_all_forms(self):
        ctx = self.ctx(200, group=123)
        self.assertTrue(ctx.check(""))
        self.assertTrue(ctx.check(None))
        self.assertTrue(ctx.check("admin") is False)
        self.assertTrue(ctx.check(50))
        self.assertFalse(ctx.check(51))
        self.assertTrue(ctx.check(ADMIN | LEVEL(50)))
        self.assertTrue(ctx.check("group_admin") is False)

    def test_check_master_string(self):
        self.assertTrue(self.ctx(100).check("master"))
        self.assertFalse(self.ctx(200).check("master"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
