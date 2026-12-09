"""LLM 层测试：用本地 mock 服务模拟 OpenAI 接口，验证工具调用闭环。

不联网、不需要 api_key。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest

from aiohttp import web

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia.config import Config
from roselia.llm.agent import Agent
from roselia.llm.client import LLMClient
from roselia.llm.registry import Tool, ToolRegistry
from roselia.llm.types import Message


class MockOpenAI:
    """两轮：第一次要求调工具，第二次给出最终回答。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(body)

        if len(self.requests) == 1:
            payload = {
                "id": "chatcmpl-1",
                "model": body.get("model"),
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "add_numbers", "arguments": "{\"a\": 2, \"b\": 3}"},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        else:
            # 校验工具结果确实被回灌
            tool_messages = [m for m in body["messages"] if m.get("role") == "tool"]
            result = tool_messages[-1]["content"] if tool_messages else "?"
            payload = {
                "id": "chatcmpl-2",
                "model": body.get("model"),
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": f"答案是 {result}"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
            }
        return web.json_response(payload)


class StubBot:
    def __init__(self, config):
        self.config = config


class TestLLM(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock = MockOpenAI()
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.mock.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]

        self._tmp = tempfile.TemporaryDirectory()
        self.config = Config(os.path.join(self._tmp.name, "t.yaml"), root=ROOT).load()
        self.config.set("llm.base_url", f"http://127.0.0.1:{port}/v1", save=False)
        self.config.set("llm.api_key", "test-key", save=False)
        self.config.set("llm.model", "mock-model", save=False)
        self.config.set("llm.max_tool_steps", 3, save=False)

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self._tmp.cleanup()

    async def test_agent_tool_loop(self):
        client = LLMClient(self.config)
        registry = ToolRegistry(StubBot(self.config))

        async def add_numbers(a: int, b: int) -> str:
            """把两个数相加"""
            return str(a + b)

        registry.add(Tool.from_function(add_numbers, plugin="test"))
        agent = Agent(client, registry, self.config)

        result = await agent.run(
            [Message(role="user", content="2+3 等于几")],
            tool_declarations=registry.declarations(),
        )

        self.assertEqual(result.text, "答案是 5")
        self.assertEqual(result.steps, 2)
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(registry.call_count, 1)

        # 第二次请求里应该带上了 assistant 的 tool_calls 和 tool 结果
        second = self.mock.requests[1]["messages"]
        self.assertTrue(any(m.get("role") == "tool" for m in second))
        self.assertTrue(any(m.get("tool_calls") for m in second if m.get("role") == "assistant"))

        await client.close()

    async def test_tool_declaration_sent(self):
        client = LLMClient(self.config)
        registry = ToolRegistry(StubBot(self.config))

        async def add_numbers(a: int, b: int) -> str:
            """把两个数相加"""
            return str(a + b)

        registry.add(Tool.from_function(add_numbers, plugin="test"))
        agent = Agent(client, registry, self.config)
        await agent.run([Message(role="user", content="算一下")],
                        tool_declarations=registry.declarations())

        tools = self.mock.requests[0].get("tools")
        self.assertTrue(tools)
        self.assertEqual(tools[0]["type"], "function")
        self.assertEqual(tools[0]["function"]["name"], "add_numbers")

        await client.close()

    async def test_usage_accumulated(self):
        client = LLMClient(self.config)
        registry = ToolRegistry(StubBot(self.config))

        async def add_numbers(a: int, b: int) -> str:
            """把两个数相加"""
            return str(a + b)

        registry.add(Tool.from_function(add_numbers, plugin="test"))
        agent = Agent(client, registry, self.config)
        await agent.run([Message(role="user", content="算")],
                        tool_declarations=registry.declarations())

        self.assertEqual(client.stats["calls"], 2)
        self.assertEqual(client.stats["prompt_tokens"], 30)

        await client.close()

    async def test_tool_error_reported(self):
        client = LLMClient(self.config)
        registry = ToolRegistry(StubBot(self.config))

        async def broken(a: int) -> str:
            """会抛异常的工具"""
            raise ValueError("坏了")

        registry.add(Tool.from_function(broken, plugin="test"))
        output = await registry.invoke("broken", {"a": 1}, None)
        self.assertIn("执行失败", output)
        self.assertEqual(registry.fail_count, 1)

        await client.close()

    async def test_missing_tool(self):
        registry = ToolRegistry(StubBot(self.config))
        output = await registry.invoke("nope", {}, None)
        self.assertIn("不存在", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
