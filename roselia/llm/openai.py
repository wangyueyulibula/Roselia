"""OpenAI 兼容 provider。

覆盖 OpenAI / DeepSeek / Moonshot / 通义 / vLLM / Ollama / one-api 等
所有暴露 ``/chat/completions`` 的服务，换 ``base_url`` 即可。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

import aiohttp

from roselia.llm.provider import Provider, ProviderError
from roselia.llm.types import Completion, Message, ToolCall, Usage
from roselia.log import get_logger

log = get_logger("llm.openai")

__all__ = ["OpenAIProvider"]


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, config: Any) -> None:
        super().__init__(config)
        self.base_url = str(config.get("llm.base_url", "https://api.openai.com/v1")).rstrip("/")
        self.api_key = str(config.get("llm.api_key", "") or "")
        self._session: aiohttp.ClientSession | None = None

    # ------------------------------------------------------------------ 内部
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout + 15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _body(self, messages: list[Message], tools: list[dict[str, Any]] | None,
              stream: bool, overrides: dict[str, Any]) -> dict[str, Any]:
        has_image = any(
            isinstance(m.content, list) and any(
                isinstance(p, dict) and p.get("type") == "image_url" for p in m.content
            )
            for m in messages
        )
        body: dict[str, Any] = {
            "model": overrides.pop("model", None) or (self.vision_model if has_image else self.model),
            "messages": [m.to_openai() for m in messages],
            "temperature": overrides.pop("temperature", self.temperature),
            "max_tokens": overrides.pop("max_tokens", self.max_tokens),
            "stream": stream,
        }
        if tools:
            body["tools"] = [{"type": "function", "function": decl} for decl in tools]
            body["tool_choice"] = overrides.pop("tool_choice", "auto")
        body.update(overrides)
        return body

    async def _post(self, payload: dict[str, Any], stream: bool) -> aiohttp.ClientResponse:
        session = await self._get_session()
        url = f"{self.base_url}/chat/completions"
        last_error = ""

        for attempt in range(3):
            try:
                response = await session.post(url, json=payload, headers=self._headers())
                if response.status == 200:
                    return response
                text = await response.text()
                last_error = f"HTTP {response.status}: {text[:300]}"
                response.release()
                # 429 / 5xx 值得重试，4xx 直接失败
                if response.status == 429 or response.status >= 500:
                    await asyncio.sleep(1.2 * (attempt + 1))
                    continue
                raise ProviderError(self.name, last_error, response.status)
            except ProviderError:
                raise
            except asyncio.TimeoutError:
                last_error = "请求超时"
                await asyncio.sleep(1.0 * (attempt + 1))
            except aiohttp.ClientError as exc:
                last_error = f"网络错误：{exc}"
                await asyncio.sleep(1.0 * (attempt + 1))

        raise ProviderError(self.name, last_error or "请求失败")

    # ------------------------------------------------------------------ 非流式
    async def chat(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                   **overrides: Any) -> Completion:
        payload = self._body(messages, tools, False, dict(overrides))
        response = await self._post(payload, stream=False)
        try:
            data = await response.json(content_type=None)
        finally:
            response.release()

        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(self.name, f"响应中没有 choices：{str(data)[:200]}")

        message = choices[0].get("message") or {}
        raw_calls = message.get("tool_calls") or []
        return Completion(
            text=str(message.get("content") or ""),
            tool_calls=[ToolCall.from_openai(c) for c in raw_calls],
            usage=Usage.from_openai(data.get("usage")),
            finish_reason=str(choices[0].get("finish_reason") or ""),
            model=str(data.get("model") or payload.get("model") or ""),
            raw=data,
        )

    # ------------------------------------------------------------------ 流式
    async def stream(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                     **overrides: Any) -> AsyncIterator[str]:
        payload = self._body(messages, tools, True, dict(overrides))
        response = await self._post(payload, stream=True)
        try:
            async for raw_line in response.content:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line or not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk == "[DONE]":
                    break
                try:
                    data = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
                for choice in data.get("choices") or []:
                    delta = choice.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        yield str(piece)
        finally:
            response.release()

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
