"""LLM 客户端：provider 选择、统计、便捷调用。"""

from __future__ import annotations

from typing import Any, AsyncIterator

from roselia.llm.gemini import GeminiProvider
from roselia.llm.openai import OpenAIProvider
from roselia.llm.provider import Provider, ProviderError
from roselia.llm.types import Completion, Message
from roselia.log import get_logger

log = get_logger("llm")

__all__ = ["LLMClient"]


class LLMClient:
    def __init__(self, config: Any) -> None:
        self.config = config
        kind = str(config.get("llm.provider", "openai")).lower()
        self.provider: Provider = GeminiProvider(config) if kind == "gemini" else OpenAIProvider(config)
        self.stats = {"calls": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0}

    # ------------------------------------------------------------ 基本能力
    @property
    def available(self) -> bool:
        return bool(str(self.config.get("llm.api_key", "") or "").strip())

    @property
    def model(self) -> str:
        return self.provider.model

    async def chat(self, messages: list[Message],
                   tools: list[dict[str, Any]] | None = None,
                   **overrides: Any) -> Completion:
        self.stats["calls"] += 1
        try:
            result = await self.provider.chat(messages, tools, **overrides)
        except ProviderError:
            self.stats["errors"] += 1
            raise
        except Exception as exc:
            self.stats["errors"] += 1
            raise ProviderError(self.provider.name, str(exc)) from exc

        self.stats["prompt_tokens"] += result.usage.prompt_tokens
        self.stats["completion_tokens"] += result.usage.completion_tokens
        return result

    async def stream(self, messages: list[Message],
                     tools: list[dict[str, Any]] | None = None,
                     **overrides: Any) -> AsyncIterator[str]:
        self.stats["calls"] += 1
        async for chunk in self.provider.stream(messages, tools, **overrides):
            yield chunk

    async def ask(self, prompt: str, system: str = "", **overrides: Any) -> str:
        """单轮问答，不带工具。用于内部任务（摘要、抽取、判定）。"""
        messages: list[Message] = []
        if system:
            messages.append(Message(role="system", content=system))
        messages.append(Message(role="user", content=prompt))
        result = await self.chat(messages, tools=None, **overrides)
        return result.text.strip()

    async def close(self) -> None:
        await self.provider.close()

    def describe(self) -> dict[str, Any]:
        data = self.provider.describe()
        data.update({
            "available": self.available,
            "calls": self.stats["calls"],
            "errors": self.stats["errors"],
            "prompt_tokens": self.stats["prompt_tokens"],
            "completion_tokens": self.stats["completion_tokens"],
        })
        return data
