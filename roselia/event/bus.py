"""事件总线。

最直觉的写法是每个事件 ``asyncio.create_task(bus.emit(...))``，再把所有
handler 并行拉起来 —— 结果是「群里发一句话，五个插件同时回」，谁也拦不住谁。
这里改成**按优先级串行**，handler 返回真值即中断传播：行为可预测，
也天然支持「指令优先于闲聊」。重活请自己 create_task。
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from roselia.event.model import Event
from roselia.log import get_logger

log = get_logger("bus")

Rule = Callable[[Any], Any]
Callback = Callable[[Any], Awaitable[Any]]


@dataclass
class Handler:
    callback: Callback
    event_type: type = Event
    rule: Rule | None = None
    priority: int = 0
    plugin: str = ""
    timeout: float = 20.0
    once: bool = False
    name: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    async def match(self, ctx: Any) -> bool:
        if not isinstance(ctx.event, self.event_type):
            return False
        if self.rule is None:
            return True
        try:
            result = self.rule(ctx)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception as exc:
            log.warning("规则判断异常 handler=%s: %s", self.name or self.callback.__name__, exc)
            return False


class Bus:
    def __init__(self, default_timeout: float = 20.0) -> None:
        self._handlers: list[Handler] = []
        self._middlewares: list[Callable[[Event], Any]] = []
        self.default_timeout = default_timeout
        self.stats: dict[str, int] = {"emitted": 0, "handled": 0, "errors": 0, "timeouts": 0}

    # ------------------------------------------------------------ 注册
    def add(self, handler: Handler) -> Handler:
        self._handlers.append(handler)
        self._handlers.sort(key=lambda h: h.priority, reverse=True)
        return handler

    def on(self, event_type: type, callback: Callback, *, rule: Rule | None = None,
           priority: int = 0, plugin: str = "", timeout: float | None = None,
           once: bool = False) -> Handler:
        return self.add(Handler(
            callback=callback, event_type=event_type, rule=rule, priority=priority,
            plugin=plugin, timeout=timeout or self.default_timeout, once=once,
            name=getattr(callback, "__name__", ""),
        ))

    def remove(self, handler: Handler) -> None:
        if handler in self._handlers:
            self._handlers.remove(handler)

    def remove_plugin(self, plugin: str) -> int:
        before = len(self._handlers)
        self._handlers = [h for h in self._handlers if h.plugin != plugin]
        return before - len(self._handlers)

    def middleware(self, func: Callable[[Event], Any]) -> None:
        """事件级前置过滤：返回 False 丢弃该事件。"""
        self._middlewares.append(func)

    # ------------------------------------------------------------ 分发
    async def dispatch(self, ctx: Any) -> None:
        event = ctx.event
        self.stats["emitted"] += 1

        for mw in list(self._middlewares):
            try:
                verdict = mw(event)
                if inspect.isawaitable(verdict):
                    verdict = await verdict
                if verdict is False:
                    log.debug("事件被中间件丢弃：%s", type(event).__name__)
                    return
            except Exception as exc:
                log.error("中间件异常：%s", exc)

        for handler in list(self._handlers):
            if not await handler.match(ctx):
                continue
            started = time.perf_counter()
            try:
                result = await asyncio.wait_for(handler.callback(ctx), timeout=handler.timeout)
            except asyncio.TimeoutError:
                self.stats["timeouts"] += 1
                log.warning("handler 超时 %.0fs：%s", handler.timeout, handler.name or handler.plugin)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                self.stats["errors"] += 1
                log.exception("handler 异常：%s", handler.name or handler.plugin)
                continue
            finally:
                cost = (time.perf_counter() - started) * 1000
                if cost > 1000:
                    log.info("慢 handler %.0fms：%s", cost, handler.name or handler.plugin)

            if handler.once:
                self.remove(handler)

            if result:
                self.stats["handled"] += 1
                ctx.handled = True
                return

    # ------------------------------------------------------------ 观测
    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "id": h.id,
                "name": h.name or h.callback.__name__,
                "event": h.event_type.__name__,
                "plugin": h.plugin,
                "priority": h.priority,
            }
            for h in self._handlers
        ]

    def __len__(self) -> int:
        return len(self._handlers)
