"""Provider 抽象。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, AsyncIterator

from roselia.llm.types import Completion, Message

__all__ = ["Provider", "ProviderError"]


class ProviderError(RuntimeError):
    def __init__(self, provider: str, message: str, status: int | None = None) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.message = message
        self.status = status


class Provider(ABC):
    name: str = "base"

    def __init__(self, config: Any) -> None:
        self.config = config
        self.model = str(config.get("llm.model", ""))
        self.vision_model = str(config.get("llm.vision_model") or self.model)
        self.temperature = float(config.get("llm.temperature", 0.8))
        self.max_tokens = int(config.get("llm.max_tokens", 1024))
        self.timeout = float(config.get("llm.timeout", 60))

    @abstractmethod
    async def chat(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                   **overrides: Any) -> Completion: ...

    @abstractmethod
    async def stream(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                     **overrides: Any) -> AsyncIterator[str]: ...

    async def close(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"provider": self.name, "model": self.model}
