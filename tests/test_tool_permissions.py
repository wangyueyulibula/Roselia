"""工具（function calling）的权限边界测试。

工具是绕过指令匹配、直接由模型调用的路径，所以权限不能只在 handler 上做。
这里验证三件事：
1. 无权限的工具不会出现在模型的声明列表里；
2. 模型硬编一个名字调用，也会被拒；
3. 内部调用（ctx=None，定时任务等）不受影响。
"""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia.llm.registry import Tool, ToolRegistry


class FakeCtx:
    def __init__(self, *, master: bool = False, admin: bool = False):
        self.is_master = master
        self.is_admin = admin


async def _echo() -> str:
    return "ok"


def build_registry() -> ToolRegistry:
    reg = ToolRegistry(bot=None)
    reg.add(Tool.from_function(_echo, name="public_tool", description="所有人可用"))
    reg.add(Tool.from_function(_echo, name="admin_tool", description="管理员可用",
                               permission="admin"))
    reg.add(Tool.from_function(_echo, name="master_tool", description="仅主人",
                               permission="master"))
    return reg


class ToolPermissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_member_sees_only_public(self):
        names = [d["name"] for d in build_registry().declarations(ctx=FakeCtx())]
        self.assertEqual(names, ["public_tool"])

    async def test_admin_sees_public_and_admin(self):
        names = [d["name"] for d in build_registry().declarations(ctx=FakeCtx(admin=True))]
        self.assertEqual(sorted(names), ["admin_tool", "public_tool"])

    async def test_master_sees_all(self):
        names = [d["name"] for d in build_registry().declarations(ctx=FakeCtx(master=True))]
        self.assertEqual(sorted(names), ["admin_tool", "master_tool", "public_tool"])

    async def test_internal_call_sees_all(self):
        """定时任务、启动钩子这类内部调用没有 ctx，不该被拦。"""
        names = [d["name"] for d in build_registry().declarations(ctx=None)]
        self.assertEqual(len(names), 3)

    async def test_invoke_rejects_escalation(self):
        """模型硬编一个名字调用高权限工具，必须被拒。"""
        reg = build_registry()
        result = await reg.invoke("master_tool", {}, FakeCtx())
        self.assertIn("无权", result)

    async def test_invoke_allows_authorized(self):
        reg = build_registry()
        self.assertEqual(await reg.invoke("master_tool", {}, FakeCtx(master=True)), "ok")
        self.assertEqual(await reg.invoke("admin_tool", {}, FakeCtx(admin=True)), "ok")

    async def test_limit_does_not_leak_higher_tools(self):
        """先按权限过滤再截断，不能因为 limit 把高权限工具挤进来。"""
        names = [d["name"] for d in build_registry().declarations(ctx=FakeCtx(), limit=5)]
        self.assertNotIn("admin_tool", names)
        self.assertNotIn("master_tool", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
