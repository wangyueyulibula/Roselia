"""插件声明式 API。

靠模块级魔法变量声明插件的话，长这样：

    plugin_description = "..."
    dynamic_imports = {"run.xxx.main": ["call_a", "call_b"]}
    function_declarations = [ {...手写 schema...} ]

这里换成一个对象 + 装饰器，声明和实现贴在一起：

    plugin = Plugin("weather", "天气查询")

    @plugin.command("天气")
    async def weather(ctx):
        await ctx.reply("晴")

    @plugin.tool()
    async def get_weather(ctx, city: str):
        '''查询某城市天气。 city: 城市名'''
        return "晴"
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Pattern

from roselia.event.bus import Handler
from roselia.event.model import Event, MessageEvent
from roselia.llm.registry import Tool
from roselia.log import get_logger

log = get_logger("plugin")

__all__ = ["Plugin", "PluginInfo"]

_SEPARATORS = (" ", "\u3000", "\t", "，", ",", ":", "：")


def _strip_prefix(text: str, prefixes: list[str]) -> tuple[str, bool]:
    for prefix in prefixes:
        if prefix and text.startswith(prefix):
            return text[len(prefix):].lstrip(), True
    return text, False


@dataclass
class PluginInfo:
    name: str
    description: str = ""
    version: str = "1.0"
    author: str = ""
    module: str = ""
    enabled: bool = True
    error: str = ""
    handlers: int = 0
    tools: int = 0


class Plugin:
    """一个插件 = 若干事件处理器 + 若干工具 + 若干定时任务。"""

    def __init__(self, name: str, description: str = "", version: str = "1.0",
                 author: str = "", priority: int = 0) -> None:
        self.name = name
        self.description = description
        self.version = version
        self.author = author
        self.priority = priority

        self.info = PluginInfo(name=name, description=description, version=version, author=author)
        self.bot: Any = None
        self._handlers: list[Handler] = []
        self._tools: list[Tool] = []
        self._schedules: list[dict[str, Any]] = []
        self._startup: list[Callable] = []
        self._shutdown: list[Callable] = []
        self._registered = False
        self.commands: list[tuple[str, str]] = []

    # ------------------------------------------------------------ 事件
    def on(self, event_type: type[Event] = MessageEvent, *, rule: Callable | None = None,
           priority: int | None = None, timeout: float | None = None,
           once: bool = False) -> Callable:
        """最底层的注册方式：直接挂事件类型。"""
        def decorator(func: Callable) -> Callable:
            self._handlers.append(Handler(
                callback=func,
                event_type=event_type,
                rule=rule,
                priority=self.priority if priority is None else priority,
                plugin=self.name,
                timeout=timeout or 20.0,
                once=once,
                name=f"{self.name}.{func.__name__}",
            ))
            return func
        return decorator

    def command(self, *names: str, require_prefix: bool = False,
                glued: bool = True, priority: int | None = None) -> Callable:
        """指令匹配：``查天气 北京`` / ``/查天气 北京`` 都会命中，剩余部分进 ``ctx.args``。"""
        def decorator(func: Callable) -> Callable:
            hint = (func.__doc__ or "").strip().splitlines()
            hint_text = hint[0].strip() if hint else ""
            for name in names:
                if name and not name.startswith("/"):
                    self.commands.append((name, hint_text))

            def rule(ctx: Any) -> bool:
                text = (ctx.pure_text or "").strip()
                if not text:
                    return False
                stripped, had_prefix = _strip_prefix(text, self._prefixes())
                if require_prefix and not had_prefix:
                    return False
                for name in names:
                    if stripped == name:
                        ctx.command, ctx.args = name, ""
                        return True
                    if stripped.startswith(name):
                        rest = stripped[len(name):]
                        if rest[:1] in _SEPARATORS:
                            ctx.command = name
                            ctx.args = rest.lstrip("".join(_SEPARATORS))
                            return True
                        if glued and rest:
                            ctx.command, ctx.args = name, rest
                            return True
                return False

            self._handlers.append(Handler(
                callback=func, event_type=MessageEvent, rule=rule,
                priority=self.priority if priority is None else priority,
                plugin=self.name, name=f"{self.name}.{func.__name__}",
            ))
            return func
        return decorator

    def keyword(self, *words: str, priority: int | None = None) -> Callable:
        """包含任一关键词即触发。"""
        def decorator(func: Callable) -> Callable:
            def rule(ctx: Any) -> bool:
                text = ctx.pure_text or ""
                for word in words:
                    if word and word in text:
                        ctx.command = word
                        return True
                return False

            self._handlers.append(Handler(
                callback=func, event_type=MessageEvent, rule=rule,
                priority=self.priority if priority is None else priority,
                plugin=self.name, name=f"{self.name}.{func.__name__}",
            ))
            return func
        return decorator

    def regex(self, pattern: str, flags: int = 0, priority: int | None = None) -> Callable:
        """正则匹配，结果放在 ``ctx.match``。"""
        compiled: Pattern[str] = re.compile(pattern, flags)

        def decorator(func: Callable) -> Callable:
            def rule(ctx: Any) -> bool:
                match = compiled.search(ctx.pure_text or "")
                if match is None:
                    return False
                ctx.match = match
                ctx.args = match.group(1) if match.groups() else match.group(0)
                return True

            self._handlers.append(Handler(
                callback=func, event_type=MessageEvent, rule=rule,
                priority=self.priority if priority is None else priority,
                plugin=self.name, name=f"{self.name}.{func.__name__}",
            ))
            return func
        return decorator

    def on_message(self, rule: Callable | None = None, priority: int | None = None) -> Callable:
        """群聊 + 私聊都会进来，适合「看所有消息」的场景。"""
        return self.on(MessageEvent, rule=rule, priority=priority)

    # ------------------------------------------------------------ 工具
    def tool(self, name: str | None = None, description: str | None = None,
             tags: tuple[str, ...] = (), permission: Any = "") -> Callable:
        """声明一个可被大模型调用的函数，schema 自动从签名推导。

        ``permission`` 支持：``""`` 不限 / ``"admin"`` / ``"master"`` /
        整数等级 / ``Perm`` 组合（见 ``roselia.core.permission``）。
        无权限的工具不会出现在模型的声明列表里，模型编名字硬调也会被拒。
        """
        def decorator(func: Callable) -> Callable:
            self._tools.append(Tool.from_function(
                func, name=name, description=description,
                plugin=self.name, tags=tags, permission=permission,
            ))
            return func
        return decorator

    # ------------------------------------------------------------ 定时
    def schedule(self, cron: str | None = None, every: float | None = None,
                 name: str | None = None) -> Callable:
        """``cron="0 9 * * *"`` 或 ``every=3600``（秒）。"""
        def decorator(func: Callable) -> Callable:
            self._schedules.append({
                "name": name or f"{self.name}.{func.__name__}",
                "func": func,
                "cron": cron,
                "every": every,
            })
            return func
        return decorator

    def on_startup(self, func: Callable) -> Callable:
        self._startup.append(func)
        return func

    def on_shutdown(self, func: Callable) -> Callable:
        self._shutdown.append(func)
        return func

    # ------------------------------------------------------------ 生命周期
    async def register(self, bot: Any) -> None:
        if self._registered:
            return
        self.bot = bot
        for handler in self._handlers:
            bot.bus.add(handler)
        for tool in self._tools:
            bot.tools.add(tool)
        for item in self._schedules:
            bot.scheduler.add(plugin=self.name, name=item["name"], func=item["func"],
                              cron=item["cron"], every=item["every"])

        self.info.handlers = len(self._handlers)
        self.info.tools = len(self._tools)
        self.info.enabled = True
        self._registered = True

        for hook in self._startup:
            try:
                result = hook()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("插件 %s 启动钩子失败", self.name)

        log.info("插件已加载：%s（%d handler / %d tool）",
                 self.name, len(self._handlers), len(self._tools))

    async def unregister(self, bot: Any) -> None:
        if not self._registered:
            return
        for hook in self._shutdown:
            try:
                result = hook()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("插件 %s 停止钩子失败", self.name)

        for handler in self._handlers:
            bot.bus.remove(handler)
        bot.tools.remove_plugin(self.name)
        bot.scheduler.remove_plugin(self.name)

        self._handlers.clear()
        self._tools.clear()
        self._schedules.clear()
        self._registered = False
        self.info.enabled = False

    # ------------------------------------------------------------ 内部
    def _prefixes(self) -> list[str]:
        if self.bot is not None:
            return self.bot.config.prefixes
        try:
            from roselia.config import current
            return current().prefixes
        except Exception:
            return ["/"]

    @property
    def registered(self) -> bool:
        return self._registered

    def __repr__(self) -> str:
        return f"Plugin({self.name!r}, handlers={len(self._handlers)}, tools={len(self._tools)})"


def plugin_of(module: Any) -> list[Plugin]:
    """从一个模块里捞出它声明的插件（支持多种写法）。"""
    found: list[Plugin] = []

    for attr in ("PLUGIN", "plugin", "plugins"):
        value = getattr(module, attr, None)
        if isinstance(value, Plugin):
            found.append(value)
        elif isinstance(value, (list, tuple)) and all(isinstance(v, Plugin) for v in value):
            found.extend(value)

    setup = getattr(module, "setup", None)
    if callable(setup) and not found:
        result = setup()
        if isinstance(result, Plugin):
            found.append(result)
        elif isinstance(result, (list, tuple)):
            found.extend(p for p in result if isinstance(p, Plugin))

    # 去重（同名只留第一个）
    unique: dict[str, Plugin] = {}
    for item in found:
        unique.setdefault(item.name, item)
    return list(unique.values())
