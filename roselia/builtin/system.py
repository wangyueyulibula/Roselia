"""系统指令：状态、插件、重载、版本。

主人指令统一要求 ``ctx.is_master``，没有隐藏后门。
"""

from __future__ import annotations

import platform
import sys
import time
from typing import Any

from roselia import Context, Plugin
from roselia.core.permission import set_user_level, user_level
from roselia.log import get_logger
from roselia.version import CODENAME, __version__

log = get_logger("system")

plugin = Plugin("system", "系统状态与插件管理", version="1.0")


def _human_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分")
    parts.append(f"{secs}秒")
    return "".join(parts)


@plugin.command("状态", "status", "/status")
async def status(ctx: Context):
    """看看我还活着没"""
    bot = plugin.bot
    data = bot.status()
    memory = data.get("memory", {})
    llm = data.get("llm", {})
    bus = data.get("bus", {})

    lines = [
        f"运行 {_human_uptime(data['uptime'])}｜已处理 {data['messages']} 条消息",
        f"协议：{data['protocol'].get('protocol')} "
        f"{'已连接' if data['connected'] else '未连接'}｜self_id={data['self_id']}",
        f"插件 {len(data['plugins'])} 个｜handler {data['handlers']} 个",
        f"消息分发：{bus.get('emitted', 0)} 次，异常 {bus.get('errors', 0)}，超时 {bus.get('timeouts', 0)}",
    ]
    if memory.get("enabled"):
        lines.append(f"记忆：{memory.get('messages', 0)} 条对话 / {memory.get('facts', 0)} 条事实"
                     f"（{memory.get('size_kb', '?')} KB）")
    if llm:
        lines.append(f"模型：{llm.get('provider')}/{llm.get('model')}"
                     f"｜调用 {llm.get('calls', 0)} 次，失败 {llm.get('errors', 0)}")
        tokens = (llm.get("prompt_tokens", 0), llm.get("completion_tokens", 0))
        lines.append(f"token：入 {tokens[0]} / 出 {tokens[1]}")

    await ctx.send("\n".join(lines))
    return True


@plugin.command("插件", "plugins")
async def plugins(ctx: Context):
    """看看装了哪些插件"""
    rows = plugin.bot.plugins.describe()
    if not rows:
        await ctx.send("一个插件都没有")
        return True
    lines = []
    for row in rows:
        mark = "✓" if row.get("enabled") else "✗"
        extra = f"（{row['handlers']}h/{row['tools']}t）" if row.get("enabled") else ""
        lines.append(f"{mark} {row['name']}：{row.get('description') or '-'}{extra}")
    await ctx.send("插件：\n" + "\n".join(lines))
    return True


@plugin.command("重载")
async def reload_plugin(ctx: Context):
    """重载插件 [名字]，不带参数则全部重载（仅主人）"""
    if not ctx.is_master:
        await ctx.send("只有主人能重载插件")
        return True

    name = (ctx.args or "").strip()
    if not name:
        count = await plugin.bot.plugins.reload_all()
        await ctx.send(f"重载了 {count} 个插件")
        return True

    if name not in plugin.bot.plugins.names():
        await ctx.send(f"没有叫 {name} 的插件")
        return True
    ok = await plugin.bot.plugins.reload(name)
    await ctx.send(f"{name} 重载{'成功' if ok else '失败'}")
    return True


@plugin.command("权限")
async def query_level(ctx: Context):
    """权限 [QQ号] —— 查看用户等级（主人/admin 恒为 999/100）"""
    from roselia.builtin.admin import _target
    target = _target(ctx) or ctx.user_id
    level = user_level(plugin.bot, target)
    label = "主人" if level >= 999 else "管理员" if level >= 100 else "普通用户"
    await ctx.send(f"用户 {target}：等级 {level}（{label}）")
    return True


@plugin.command("设置权限")
async def change_level(ctx: Context):
    """设置权限 @某人 0-99 —— 仅主人，设置自定义等级"""
    if not ctx.is_master:
        await ctx.send("只有主人能调整权限")
        return True
    from roselia.builtin.admin import _target
    target = _target(ctx)
    if not target:
        await ctx.send("要设置谁？@ 一下或给个 QQ 号")
        return True
    import re
    match = re.search(r"\d+", ctx.args or "")
    if not match:
        await ctx.send("用法：设置权限 @某人 等级（0-99）")
        return True
    value = set_user_level(plugin.bot, target, int(match.group()))
    await ctx.send(f"用户 {target} 的等级已设为 {value}")
    return True


@plugin.command("版本", "version")
async def version(ctx: Context):
    """看看版本号"""
    await ctx.send(
        f"Roselia {__version__}（{CODENAME}）\n"
        f"Python {platform.python_version()} · {sys.platform}"
    )
    return True


@plugin.command("重启")
async def restart(ctx: Context):
    """重启进程（仅主人）"""
    if not ctx.is_master:
        await ctx.send("只有主人能重启")
        return True
    await ctx.send("重启中…")
    log.warning("收到重启指令，退出进程")

    async def _exit():
        import asyncio
        import os
        await asyncio.sleep(1.0)
        os._exit(0)

    import asyncio
    asyncio.create_task(_exit())
    return True


@plugin.tool("bot_status", "查询机器人当前的运行状态、插件数量、记忆条数")
async def tool_status() -> str:
    bot = plugin.bot
    data = bot.status()
    return (f"运行 {_human_uptime(data['uptime'])}，"
            f"已处理 {data['messages']} 条消息，"
            f"插件 {len(data['plugins'])} 个，"
            f"记忆 {data.get('memory', {}).get('messages', 0)} 条")
