"""Agent 循环：模型 → 工具 → 模型 → ……

如果让每个 provider 自己实现工具循环，接一个模型就要重写一遍 schema 适配。
这里把循环抽出来，provider 只负责「一次请求」，循环逻辑只写一份。
"""

from __future__ import annotations

from typing import Any

from roselia.llm.types import Message
from roselia.log import get_logger

log = get_logger("agent")

__all__ = ["Agent", "AgentResult"]


class AgentResult:
    def __init__(self, text: str, steps: int, tool_calls: int) -> None:
        self.text = text
        self.steps = steps
        self.tool_calls = tool_calls

    def __repr__(self) -> str:
        return f"AgentResult(steps={self.steps}, tools={self.tool_calls})"


class Agent:
    def __init__(self, client: Any, tools: Any, config: Any) -> None:
        self.client = client
        self.tools = tools
        self.config = config
        self.max_steps = int(config.get("llm.max_tool_steps", 6))

    async def run(self, messages: list[Message], ctx: Any = None,
                  tool_declarations: list[dict[str, Any]] | None = None,
                  max_steps: int | None = None) -> AgentResult:
        """跑完整个工具循环，返回最终文本。"""
        steps = 0
        executed = 0
        limit = max_steps or self.max_steps

        while steps < limit:
            steps += 1
            completion = await self.client.chat(messages, tool_declarations)

            if not completion.wants_tools:
                return AgentResult(completion.text.strip(), steps, executed)

            messages.append(Message(
                role="assistant",
                content=completion.text,
                tool_calls=completion.tool_calls,
            ))

            for call in completion.tool_calls:
                executed += 1
                log.info("调用工具 %s(%s)", call.name, call.arguments)
                result = await self.tools.invoke(call.name, call.arguments, ctx)
                messages.append(Message(
                    role="tool",
                    content=result,
                    tool_call_id=call.id,
                    name=call.name,
                ))

        # 步数用尽：让模型基于已有工具结果收个尾
        messages.append(Message(
            role="user",
            content="（系统提示：工具调用次数已达上限，请直接用已有信息回答，不要再调用工具。）",
        ))
        final = await self.client.chat(messages, tools=None)
        return AgentResult(final.text.strip(), steps + 1, executed)
