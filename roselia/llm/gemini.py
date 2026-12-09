"""Google Gemini provider（REST，无需官方 SDK）。

用 ``generateContent`` / ``streamGenerateContent`` 两个端点，
把 Roselia 的通用 Message 翻译成 Gemini 的 contents/parts 结构。
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, AsyncIterator

import aiohttp

from roselia.llm.provider import Provider, ProviderError
from roselia.llm.types import Completion, Message, ToolCall, Usage
from roselia.log import get_logger

log = get_logger("llm.gemini")

__all__ = ["GeminiProvider"]


class GeminiProvider(Provider):
    name = "gemini"

    def __init__(self, config: Any) -> None:
        super().__init__(config)
        self.api_key = str(config.get("llm.api_key", "") or "")
        self.base_url = str(
            config.get("llm.gemini_base", "https://generatiroselianguage.googleapis.com/v1beta")
        ).rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout + 15)
            )
        return self._session

    # ------------------------------------------------------------------ 转换
    def _convert(self, messages: list[Message]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        system_parts: list[dict[str, Any]] = []
        contents: list[dict[str, Any]] = []

        for message in messages:
            if message.role == "system":
                system_parts.append({"text": message.text})
                continue

            if message.role == "tool":
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            "name": message.name or "tool",
                            "response": {"result": message.text},
                        }
                    }],
                })
                continue

            if message.role == "assistant":
                parts: list[dict[str, Any]] = []
                if message.text:
                    parts.append({"text": message.text})
                for call in message.tool_calls:
                    parts.append({"functionCall": {"name": call.name, "args": call.arguments}})
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue

            contents.append({"role": "user", "parts": self._parts(message.content)})

        system = {"parts": system_parts} if system_parts else None
        return system, contents

    @staticmethod
    def _parts(content: Any) -> list[dict[str, Any]]:
        if isinstance(content, str):
            return [{"text": content}] if content else []
        parts: list[dict[str, Any]] = []
        for item in content or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append({"text": str(item.get("text", ""))})
            elif item.get("type") == "image_url":
                url = str((item.get("image_url") or {}).get("url") or "")
                if url.startswith("data:") and ";base64," in url:
                    header, _, payload = url.partition(";base64,")
                    mime = header[5:] or "image/png"
                    parts.append({"inlineData": {"mimeType": mime, "data": payload}})
                elif url:
                    parts.append({"text": f"[图片：{url}]"})
        return parts

    # ------------------------------------------------------------------ 请求
    async def _post(self, model: str, payload: dict[str, Any], stream: bool) -> aiohttp.ClientResponse:
        session = await self._get_session()
        action = "streamGenerateContent" if stream else "generateContent"
        url = f"{self.base_url}/models/{model}:{action}"
        params = {"key": self.api_key}
        if stream:
            params["alt"] = "sse"

        last_error = ""
        for attempt in range(3):
            try:
                response = await session.post(url, json=payload, params=params)
                if response.status == 200:
                    return response
                text = await response.text()
                last_error = f"HTTP {response.status}: {text[:300]}"
                response.release()
                if response.status in (429, 500, 503):
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise ProviderError(self.name, last_error, response.status)
            except ProviderError:
                raise
            except asyncio.TimeoutError:
                last_error = "请求超时"
                await asyncio.sleep(1.2 * (attempt + 1))
            except aiohttp.ClientError as exc:
                last_error = f"网络错误：{exc}"
                await asyncio.sleep(1.2 * (attempt + 1))
        raise ProviderError(self.name, last_error or "请求失败")

    def _payload(self, messages: list[Message], tools: list[dict[str, Any]] | None,
                 overrides: dict[str, Any]) -> dict[str, Any]:
        system, contents = self._convert(messages)
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": overrides.pop("temperature", self.temperature),
                "maxOutputTokens": overrides.pop("max_tokens", self.max_tokens),
            },
        }
        if system:
            payload["systemInstruction"] = system
        if tools:
            payload["tools"] = [{"functionDeclarations": tools}]
        payload.update(overrides)
        return payload

    # ------------------------------------------------------------------ 非流式
    async def chat(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                   **overrides: Any) -> Completion:
        model = str(overrides.pop("model", None) or self.model)
        payload = self._payload(messages, tools, dict(overrides))
        response = await self._post(model, payload, stream=False)
        try:
            data = await response.json(content_type=None)
        finally:
            response.release()

        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            raise ProviderError(self.name, f"没有候选结果：{feedback or str(data)[:200]}")

        parts = (candidates[0].get("content") or {}).get("parts") or []
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for part in parts:
            if "text" in part:
                text_parts.append(str(part["text"]))
            elif "functionCall" in part:
                call = part["functionCall"] or {}
                calls.append(ToolCall(
                    id=f"gemini-{len(calls)}",
                    name=str(call.get("name") or ""),
                    arguments=call.get("args") or {},
                ))

        meta = data.get("usageMetadata") or {}
        return Completion(
            text="".join(text_parts),
            tool_calls=calls,
            usage=Usage(
                prompt_tokens=int(meta.get("promptTokenCount") or 0),
                completion_tokens=int(meta.get("candidatesTokenCount") or 0),
                total_tokens=int(meta.get("totalTokenCount") or 0),
            ),
            finish_reason=str(candidates[0].get("finishReason") or ""),
            model=model,
            raw=data,
        )

    # ------------------------------------------------------------------ 流式
    async def stream(self, messages: list[Message], tools: list[dict[str, Any]] | None = None,
                     **overrides: Any) -> AsyncIterator[str]:
        model = str(overrides.pop("model", None) or self.model)
        payload = self._payload(messages, tools, dict(overrides))
        response = await self._post(model, payload, stream=True)
        try:
            async for raw_line in response.content:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    data = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
                for candidate in data.get("candidates") or []:
                    for part in (candidate.get("content") or {}).get("parts") or []:
                        if "text" in part:
                            yield str(part["text"])
        finally:
            response.release()

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
