"""WebUI 冒烟测试：在进程内起服务、打接口、断言结果。

单独跑：``python tests/smoke_webui.py``
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import aiohttp

from roselia.config import Config
from roselia.core.bot import Bot
from roselia.event.model import GroupMessageEvent, Sender
from roselia.message.chain import MessageChain
from roselia.protocol.base import Protocol
from roselia.webui import WebUI


class FakeProtocol(Protocol):
    name = "fake"

    def __init__(self, config, emit):
        super().__init__(config, emit)
        self.self_id = 999
        self.sent = []

    async def start(self):
        self._connected = True

    async def stop(self):
        self._connected = False

    async def call(self, action, **params):
        self.sent.append({"action": action, **params})
        return {"status": "ok", "data": {"message_id": len(self.sent)}}


async def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    port = 15071
    config = Config(os.path.join(tmp.name, "roselia.yaml"), root=ROOT).load()
    config.set("memory.path", os.path.join(tmp.name, "t.db"), save=False)
    config.set("log.file", os.path.join(tmp.name, "t.log"), save=False)
    config.set("webui.port", port, save=False)
    config.set("plugins.dirs", ["roselia/builtin"], save=False)
    config.set("features.rss.enable", False, save=False)
    config.set("scheduler.enable", False, save=False)
    config.set("bot.master", [200], save=False)

    bot = Bot(config)
    bot.protocol = FakeProtocol(config, bot._on_event)
    bot.webui = WebUI(bot)
    await bot.webui.start()
    await bot.start()

    # 造一点数据
    event = GroupMessageEvent(
        post_type="message", self_id=999, message_id=1, user_id=200, group_id=123,
        chain=MessageChain.from_onebot("帮助"),
        sender=Sender(user_id=200, nickname="小明"),
    )
    await bot.emit(event)
    bot.memory.add_fact(200, "喜欢喝美式")
    bot.memory.add_message("group:123", "小明：今天好热", role="user", user_id=200, name="小明")
    bot.memory.add_message("group:123", "确实，开空调吧", role="assistant")

    base = f"http://127.0.0.1:{port}"
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "ok  " if condition else "FAIL"
        print(f"[{status}] {name} {detail}")
        if not condition:
            failures.append(name)

    async with aiohttp.ClientSession() as session:
        async with session.get(base + "/") as resp:
            body = await resp.text()
            check("GET /", resp.status == 200 and "Roselia 控制台" in body, f"{len(body)} bytes")

        async with session.get(base + "/api/status") as resp:
            data = await resp.json()
            check("GET /api/status", resp.status == 200 and data["self_id"] == 999,
                  f"plugins={len(data['plugins'])}")
            check("status.messages", data["messages"] >= 1, f"messages={data['messages']}")

        async with session.get(base + "/api/plugins") as resp:
            data = await resp.json()
            names = [p["name"] for p in data["plugins"]]
            check("GET /api/plugins", "chat" in names and "basic" in names, ",".join(names))

        async with session.get(base + "/api/tools") as resp:
            data = await resp.json()
            check("GET /api/tools", any(t["name"] == "get_weather" for t in data["tools"]),
                  f"{len(data['tools'])} tools")

        async with session.get(base + "/api/config") as resp:
            data = await resp.json()
            check("GET /api/config", data["config"]["bot"]["name"] is not None)
            check("config 脱敏", "****" in str(data["config"]["llm"]["api_key"]) or
                  data["config"]["llm"]["api_key"] == "")

        async with session.get(base + "/api/memory") as resp:
            data = await resp.json()
            check("GET /api/memory", data["stats"]["messages"] >= 1,
                  f"scopes={len(data['scopes'])}")

        async with session.get(base + "/api/memory/group%3A123") as resp:
            data = await resp.json()
            check("GET /api/memory/{scope}", len(data["messages"]) >= 1)

        async with session.post(base + "/api/chat",
                                json={"text": "你好"}) as resp:
            check("POST /api/chat（无 key 应 400）", resp.status == 400)

        async with session.get(base + "/api/tasks") as resp:
            data = await resp.json()
            check("GET /api/tasks", isinstance(data["tasks"], list))

        async with session.ws_connect(base + "/ws") as ws:
            hello = await ws.receive_json()
            check("GET /ws", hello.get("type") == "hello", str(hello))

    await bot.webui.stop()
    await bot.stop()
    tmp.cleanup()

    print()
    if failures:
        print("失败项：", ", ".join(failures))
        return 1
    print("WebUI 冒烟测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
