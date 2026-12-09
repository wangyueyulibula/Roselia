"""协议层抽象。

一个 ``Protocol`` 只做两件事：
1. 把远端的事件流变成 ``Event`` 交给上层；
2. 把 ``call(action, **params)`` 变成一个远端 API 调用。

发送、富文本转换这些都属于业务语义，放在 ``Bot`` 里，协议层不掺和。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable

from roselia.event.model import Event

__all__ = ["Protocol", "ProtocolError", "EmitFn"]

EmitFn = Callable[[Event], Awaitable[None]]


class ProtocolError(RuntimeError):
    """协议端返回失败，或调用本身失败。"""

    def __init__(self, action: str, message: str, code: Any = None) -> None:
        super().__init__(f"[{action}] {message}")
        self.action = action
        self.message = message
        self.code = code


class Protocol(ABC):
    name: str = "base"

    def __init__(self, config: Any, emit: EmitFn) -> None:
        self.config = config
        self._emit = emit
        self.self_id: int = int(config.get("bot.self_id", 0) or 0)
        self._connected = False

    # ------------------------------------------------------------ 生命周期
    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    # ------------------------------------------------------------ API
    @abstractmethod
    async def call(self, action: str, **params: Any) -> dict[str, Any]:
        """返回完整响应体（含 status / retcode / data）。失败应抛 ProtocolError。"""

    async def call_data(self, action: str, **params: Any) -> Any:
        response = await self.call(action, **params)
        return response.get("data")

    # ------------------------------------------------------------ 状态
    @property
    def connected(self) -> bool:
        return self._connected

    def describe(self) -> dict[str, Any]:
        return {
            "protocol": self.name,
            "connected": self.connected,
            "self_id": self.self_id,
        }
