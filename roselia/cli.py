"""命令行入口（``python -m roselia`` 与 ``python main.py`` 共用）。"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys

from roselia.config import load_config
from roselia.core.bot import Bot
from roselia.log import get_logger, setup_logging
from roselia.version import __version__

log = get_logger("main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="roselia", description="Roselia QQ 机器人框架")
    parser.add_argument("-c", "--config", default="config/roselia.yaml", help="配置文件路径")
    parser.add_argument("--log-level", default=None, help="覆盖日志级别")
    parser.add_argument("--no-webui", action="store_true", help="不启动 WebUI")
    parser.add_argument("--check", action="store_true",
                        help="只做自检：加载配置和插件，不连接协议端")
    parser.add_argument("--version", action="version", version=f"Roselia {__version__}")
    return parser.parse_args(argv)


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #

def _port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _split_ws_url(url: str) -> tuple[str, int]:
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    return host, port


def _report(config, bot: "Bot") -> bool:
    """打印自检报告，返回是否可以正常聊天。"""
    line = "─" * 58
    print(f"\n{line}\n  Roselia {__version__} 自检\n{line}")

    print(f"  配置文件    {config.path}")
    print(f"  机器人名    {config.bot_name}")
    print(f"  主人        {config.get('bot.master') or '（未设置，管理指令不可用）'}")
    print(f"  日志级别    {config.get('log.level')}")

    protocol_type = config.get("protocol.type")
    mode = config.get("protocol.onebot11.mode") if protocol_type == "onebot11" else "—"
    print(f"  协议        {protocol_type} / {mode}")

    healthy = True

    # ---- 协议端可达性 ----
    if protocol_type == "onebot11" and mode == "ws_client":
        url = str(config.get("protocol.onebot11.url") or "")
        host, port = _split_ws_url(url)
        reachable = _port_open(host, port)
        print(f"  协议端      {url}  {'可达' if reachable else '不可达'}")
        if reachable:
            print("              ⚠ 该地址已有服务在监听。如果上面已经跑着另一个机器人，")
            print("                两个程序会同时收到消息并各自回复。启动前请先关掉另一个。")
    elif protocol_type == "onebot11" and mode == "ws_server":
        host = config.get("protocol.onebot11.server.host")
        port = int(config.get("protocol.onebot11.server.port") or 8080)
        busy = _port_open(str(host) if str(host) != "0.0.0.0" else "127.0.0.1", port)
        print(f"  监听         {host}:{port}  {'端口已被占用' if busy else '可用'}")
        if busy:
            healthy = False
    elif protocol_type == "onebot11" and mode == "http":
        base = str(config.get("protocol.onebot11.api_base") or "")
        host, port = _split_ws_url(base)
        print(f"  API         {base}  {'可达' if _port_open(host, port) else '不可达'}")

    # ---- 模型 ----
    llm = bot.llm.describe() if bot.llm else {}
    key_set = bool(str(config.get("llm.api_key") or "").strip())
    print(f"  模型        {llm.get('provider')} / {llm.get('model')}  "
          f"{'key 已配置' if key_set else '⚠ key 未配置，AI 对话不可用'}")
    if not key_set:
        healthy = False

    # ---- 插件 ----
    plugins = bot.plugins.describe() if bot.plugins else []
    ok = [p for p in plugins if p.get("enabled")]
    failed = [p for p in plugins if p.get("error")]
    print(f"  插件        {len(ok)} 个已加载，{len(failed)} 个失败")
    for item in plugins:
        mark = "✗" if item.get("error") else "·"
        extra = f"  {item['error']}" if item.get("error") else \
            f"  {item['handlers']} handler / {item['tools']} tool"
        print(f"              {mark} {item['name']:<12}{extra}")
        if item.get("error"):
            healthy = False

    print(f"  工具        {len(bot.tools) if bot.tools else 0} 个可被模型调用")
    print(f"  handler     {len(bot.bus)} 个")

    # ---- 存储 ----
    stats = bot.memory.stats() if bot.memory else {}
    print(f"  记忆库      {stats.get('path', '—')}  "
          f"{stats.get('messages', 0)} 条对话 / {stats.get('facts', 0)} 条事实"
          f"  {'FTS5' if stats.get('fts') else 'LIKE'}")

    if config.get("webui.enable", True):
        print(f"  控制台      http://{config.get('webui.host')}:{config.get('webui.port')}")

    print(line)
    print("  自检完成，可以启动：python main.py" if healthy
          else "  自检完成，但上面有 ⚠ 项，建议先补齐配置")
    print(f"{line}\n")
    return healthy


async def run(args: argparse.Namespace, root: str | None = None) -> int:
    root = root or os.getcwd()
    config_path = args.config if os.path.isabs(args.config) else os.path.join(root, args.config)
    config = load_config(config_path, root=root)

    # 自检时把日志压到 WARNING，让报告本身看得清
    level = args.log_level or ("WARNING" if args.check else str(config.get("log.level", "INFO")))
    setup_logging(
        level=level,
        file=config.path_of(str(config.get("log.file", "data/logs/roselia.log"))),
        rotate_mb=int(config.get("log.rotate_mb", 8)),
    )

    bot = Bot(config)

    if args.check:
        await bot.prepare()
        healthy = _report(config, bot)
        await bot.stop()
        return 0 if healthy else 1

    log.info("Roselia %s 启动中…", __version__)

    if config.get("webui.enable", True) and not args.no_webui:
        from roselia.webui import WebUI
        bot.webui = WebUI(bot)
        await bot.webui.start()

    await bot.start()
    config.start_watch()

    stop_event = asyncio.Event()

    def _request_stop(*_: object) -> None:
        log.info("收到退出信号，正在关闭…")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass

    await stop_event.wait()
    await bot.stop()
    return 0


def main(argv: list[str] | None = None, root: str | None = None) -> None:
    args = parse_args(argv)
    code = 0
    try:
        code = asyncio.run(run(args, root)) or 0
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("启动失败")
        code = 1
    sys.exit(code)
