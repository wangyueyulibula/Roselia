"""工具（function calling）注册表。

一个 ``Tool`` 就是一个可以被大模型调用的函数。注册表负责：
1. 收集所有插件声明的工具；
2. 按开关/数量裁剪后转成模型需要的声明；
3. 收到模型调用时做参数清洗、上下文注入、结果序列化。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from roselia.llm.schema import schema_for_tool
from roselia.log import get_logger

log = get_logger("tools")

__all__ = ["Tool", "ToolRegistry"]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    func: Callable
    plugin: str = ""
    enabled: bool = True
    tags: tuple[str, ...] = field(default_factory=tuple)
    # 最低权限："" 不限 / "admin" / "master" / 整数等级 / Perm 组合
    permission: Any = ""

    @property
    def declaration(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    @classmethod
    def from_function(cls, func: Callable, name: str | None = None,
                      description: str | None = None, plugin: str = "",
                      tags: tuple[str, ...] = (),
                      permission: Any = "") -> "Tool":
        schema = schema_for_tool(func, name=name, description=description)
        return cls(
            name=schema["name"],
            description=schema["description"],
            parameters=schema["parameters"],
            func=func,
            plugin=plugin,
            tags=tags,
            permission=permission,
        )


class ToolRegistry:
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._tools: dict[str, Tool] = {}
        self.call_count = 0
        self.fail_count = 0

    # ------------------------------------------------------------ 注册
    def add(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            log.warning("工具重名，后者覆盖：%s（%s → %s）",
                        tool.name, self._tools[tool.name].plugin, tool.plugin)
        self._tools[tool.name] = tool
        return tool

    def remove_plugin(self, plugin: str) -> int:
        names = [n for n, t in self._tools.items() if t.plugin == plugin]
        for name in names:
            self._tools.pop(name, None)
        return len(names)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    # ------------------------------------------------------------ 对外声明
    @staticmethod
    def allowed(tool: "Tool", ctx: Any) -> bool:
        """判断当前上下文有没有权限调用这个工具。

        ``ctx`` 为 None 时（定时任务、启动钩子等内部调用）视为内部可信。
        """
        if not tool.permission:
            return True
        if ctx is None:
            return True
        if getattr(ctx, "is_master", False):
            return True
        check = getattr(ctx, "check", None)
        if check is not None:
            return check(tool.permission)
        # 没有 check 方法的简易 ctx（测试、第三方集成）走保守兜底
        if isinstance(tool.permission, str):
            return tool.permission.lower() in ("", "admin") and bool(
                getattr(ctx, "is_admin", False))
        return False

    def declarations(self, disabled: set[str] | None = None,
                     limit: int | None = None,
                     ctx: Any = None) -> list[dict[str, Any]]:
        disabled = disabled or set()
        items = [t for t in self._tools.values()
                 if t.enabled and t.name not in disabled and self.allowed(t, ctx)]
        if limit and len(items) > limit:
            # 超量时优先保留「带必填参数」的工具，它们通常更具体、更有用
            items.sort(key=lambda t: len(t.parameters.get("required") or []), reverse=True)
            items = items[:limit]
        return [t.declaration for t in items]

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "plugin": t.plugin,
                "enabled": t.enabled,
                "required": t.parameters.get("required", []),
            }
            for t in sorted(self._tools.values(), key=lambda x: (x.plugin, x.name))
        ]

    # ------------------------------------------------------------ 调用
    async def invoke(self, name: str, arguments: dict[str, Any] | str | None,
                     ctx: Any = None) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return f"错误：不存在名为 {name} 的工具"
        if not tool.enabled:
            return f"错误：工具 {name} 已被禁用"
        if not self.allowed(tool, ctx):
            # 声明阶段已经过滤掉了，走到这里是模型硬编了一个名字。
            log.warning("拒绝越权调用工具 %s", name)
            return "错误：当前用户无权使用这个工具"

        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                arguments = {}
        arguments = dict(arguments or {})

        # 只保留签名里存在的参数，模型偶尔会多编几个
        signature = inspect.signature(tool.func)
        accepted = set(signature.parameters)
        cleaned = {k: v for k, v in arguments.items() if k in accepted}

        injected: dict[str, Any] = {}
        if "ctx" in accepted:
            injected["ctx"] = ctx
        if "bot" in accepted:
            injected["bot"] = self.bot
        if "config" in accepted:
            injected["config"] = self.bot.config

        self.call_count += 1
        try:
            result = tool.func(**cleaned, **injected)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            self.fail_count += 1
            log.warning("工具 %s 执行失败：%s: %s", name, type(exc).__name__, exc)
            return f"错误：工具 {name} 执行失败（{type(exc).__name__}: {exc}）"

        return self._stringify(result)

    @staticmethod
    def _stringify(result: Any) -> str:
        if result is None:
            return "ok"
        if isinstance(result, str):
            return result
        if isinstance(result, (dict, list)):
            try:
                return json.dumps(result, ensure_ascii=False, default=str)
            except TypeError:
                return str(result)
        return str(result)

    def stats(self) -> dict[str, Any]:
        return {
            "tools": len(self._tools),
            "calls": self.call_count,
            "failures": self.fail_count,
        }
