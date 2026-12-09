"""会话上下文与记忆整理。

``SessionStore`` 负责把「数据库里的消息」拼成「模型能吃的消息列表」；
``Curator`` 负责在空闲时把对话蒸馏成长期事实和主观印象 —— 这一步是
「她记得你」和「她只是复读上下文」的分界线。
"""

from __future__ import annotations

import json
import re
from typing import Any

from roselia.llm.types import Message
from roselia.log import get_logger
from roselia.memory.store import Memory

log = get_logger("session")

__all__ = ["SessionStore", "Curator"]

_FACT_PROMPT = """从下面这段对话里，抽取关于「{name}」的、值得长期记住的事实。

规则：
- 只抽稳定信息：身份、职业、所在地、爱好、习惯、明确说过的偏好、重要经历。
- 不要抽一次性的情绪、玩笑、当下正在做的事。
- 每条不超过 30 字，用第三人称陈述，例如「养了一只叫豆豆的猫」。
- 没有值得记的就返回空数组。
- 只输出 JSON 数组，不要解释。

对话：
{dialogue}
"""

_IMPRESSION_PROMPT = """根据下面的对话，用两三句话概括你对「{name}」的印象。

要求：只写你真实观察到的特点（说话风格、性格、兴趣、和其他人的关系），
不要复述具体事件，不要编造。直接输出这段印象，不要加前缀。

对话：
{dialogue}
"""


class SessionStore:
    def __init__(self, memory: Memory, config: Any) -> None:
        self.memory = memory
        self.config = config

    @property
    def window(self) -> int:
        return int(self.config.get("chat.context.window", 24))

    @property
    def ttl(self) -> float:
        return float(self.config.get("chat.context.ttl_minutes", 120)) * 60

    # ------------------------------------------------------------ 写入
    def add_user(self, scope: str, user_id: int, name: str, text: str) -> None:
        if not text.strip():
            return
        content = f"{name}：{text}" if name else text
        self.memory.add_message(scope, content, role="user", user_id=user_id, name=name)

    def add_assistant(self, scope: str, text: str) -> None:
        if text.strip():
            self.memory.add_message(scope, text, role="assistant")

    # ------------------------------------------------------------ 读取
    def build(self, scope: str, limit: int | None = None,
              include_summary: bool = True) -> list[Message]:
        limit = limit or self.window
        history = self.memory.history(scope, limit=limit)
        messages: list[Message] = []

        if include_summary:
            summary = self.memory.summary(scope)
            if summary:
                messages.append(Message(
                    role="system",
                    content=f"【之前聊过的大致内容】\n{summary}",
                ))

        for row in history:
            role = "assistant" if row.get("role") == "assistant" else "user"
            messages.append(Message(role=role, content=str(row.get("content") or "")))
        return messages

    def idle_seconds(self, scope: str) -> float:
        import time
        last = self.memory.last_active(scope)
        return time.time() - last if last else 1e9

    def reset(self, scope: str) -> int:
        self.memory.set_summary(scope, "")
        return self.memory.clear_scope(scope)


class Curator:
    """把对话蒸馏成长期记忆。所有 LLM 调用都是「尽力而为」，失败就跳过。"""

    def __init__(self, memory: Memory, config: Any, llm: Any = None) -> None:
        self.memory = memory
        self.config = config
        self.llm = llm

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("memory.facts.auto_extract", True))

    async def extract_facts(self, user_id: int, name: str, scope: str,
                            dialogue: str) -> list[str]:
        if not self.enabled or self.llm is None or not dialogue.strip():
            return []
        if not self.llm.available:
            return []
        try:
            raw = await self.llm.ask(
                _FACT_PROMPT.format(name=name or user_id, dialogue=dialogue[-3000:]),
                system="你是一个只做信息抽取的工具，输出必须是合法 JSON。",
                temperature=0.2,
                max_tokens=300,
            )
        except Exception as exc:
            log.debug("事实抽取失败：%s", exc)
            return []

        facts = self._parse_array(raw)
        for fact in facts:
            self.memory.add_fact(user_id, fact, scope=scope)
        if facts:
            log.info("为用户 %s 记录 %d 条事实", user_id, len(facts))
        return facts

    async def update_impression(self, target_id: int, kind: str, name: str,
                                dialogue: str) -> str:
        if not self.config.get("memory.impression.enable", True):
            return ""
        if self.llm is None or not self.llm.available or not dialogue.strip():
            return ""
        try:
            text = await self.llm.ask(
                _IMPRESSION_PROMPT.format(name=name or target_id, dialogue=dialogue[-3000:]),
                system="你在做观察记录，语言简洁、具体、不夸张。",
                temperature=0.4,
                max_tokens=200,
            )
        except Exception as exc:
            log.debug("印象更新失败：%s", exc)
            return ""
        text = text.strip()
        if text:
            self.memory.set_impression(target_id, kind, text)
        return text

    async def summarize(self, scope: str, dialogue: str) -> str:
        if self.llm is None or not self.llm.available or not dialogue.strip():
            return ""
        try:
            text = await self.llm.ask(
                "把下面的聊天压缩成三到五句中文摘要，保留人物、话题走向和结论，"
                "不要逐句复述：\n\n" + dialogue[-4000:],
                system="你在做会议纪要，输出平实的中文。",
                temperature=0.3,
                max_tokens=300,
            )
        except Exception:
            return ""
        if text:
            self.memory.set_summary(scope, text.strip())
        return text.strip()

    @staticmethod
    def _parse_array(raw: str) -> list[str]:
        raw = raw.strip()
        # 兼容 ```json ... ``` 包裹
        fenced = re.search(r"```(?:json)?\s*(.+?)\s*```", raw, re.S)
        if fenced:
            raw = fenced.group(1).strip()
        start, end = raw.find("["), raw.rfind("]")
        if start >= 0 and end > start:
            raw = raw[start:end + 1]
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        return [str(item).strip() for item in data if str(item).strip()][:8]
