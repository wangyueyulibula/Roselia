"""定时提醒。

时间解析只做常见说法（「10分钟后」「明天9点」「每天9点」「每周一8点」），
复杂表达交给模型 —— 模型解析完再调 ``create_reminder`` 工具，
两条路最后落到同一个调度器。
"""

from __future__ import annotations

import re
import time
from typing import Any

from roselia import Context, Plugin
from roselia.log import get_logger

log = get_logger("schedule")

plugin = Plugin("schedule", "定时提醒", version="1.0")

_WEEKDAYS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0,
             "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 0}


# --------------------------------------------------------------------------- #
# 时间解析
# --------------------------------------------------------------------------- #

def parse_when(text: str) -> dict[str, Any]:
    """返回 ``{"delay": 秒}`` 或 ``{"cron": "..."}`` 或 ``{}``。"""
    raw = (text or "").strip()
    if not raw:
        return {}

    # 每天 / 每周 / 每月
    daily = re.search(r"每天\s*(\d{1,2})\s*[点:：时]", raw)
    if daily:
        hour = min(23, int(daily.group(1)))
        return {"cron": f"0 {hour} * * *", "label": f"每天 {hour}:00"}

    weekly = re.search(r"每周([一二三四五六日天1-7])\s*(?:的)?\s*(\d{1,2})\s*[点:：时]", raw)
    if weekly:
        weekday = _WEEKDAYS.get(weekly.group(1), 1)
        hour = min(23, int(weekly.group(2)))
        return {"cron": f"0 {hour} * * {weekday}", "label": f"每周{weekly.group(1)} {hour}:00"}

    hourly = re.search(r"每\s*(\d{1,2})\s*小时", raw)
    if hourly:
        hours = max(1, int(hourly.group(1)))
        return {"every": hours * 3600, "label": f"每 {hours} 小时"}

    # 相对时间
    rel = re.search(r"(\d+)\s*(秒|分钟|分|小时|天)", raw)
    if rel:
        value = int(rel.group(1))
        unit = rel.group(2)
        seconds = {"秒": 1, "分钟": 60, "分": 60, "小时": 3600, "天": 86400}[unit]
        return {"delay": value * seconds, "label": f"{value}{unit}后"}

    if "半小时" in raw:
        return {"delay": 1800, "label": "半小时后"}

    # 明天 / 今天 + 时刻
    clock = re.search(r"(\d{1,2})\s*[点:：]\s*(\d{0,2})", raw)
    if clock:
        hour = min(23, int(clock.group(1)))
        minute = min(59, int(clock.group(2) or 0))
        now = time.localtime()
        target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
        if "明天" in raw:
            target += 86400
        elif target <= time.time():
            target += 86400
        return {"delay": max(30, target - time.time()), "label": f"{hour:02d}:{minute:02d}"}

    return {}


def _split_time(text: str) -> tuple[str, str]:
    """把「10分钟后 喝水」拆成 (时间描述, 内容)。"""
    raw = (text or "").strip()
    patterns = [
        r"^(每天\s*\d{1,2}\s*[点:：时])",
        r"^(每周[一二三四五六日天1-7]\s*\d{1,2}\s*[点:：时])",
        r"^(每\s*\d{1,2}\s*小时)",
        r"^(半小时后)",
        r"^(\d+\s*(?:秒|分钟|分|小时|天)后?)",
        r"^(明天\s*\d{1,2}\s*[点:：]\s*\d{0,2})",
        r"^(\d{1,2}\s*[点:：]\s*\d{0,2})",
    ]
    for pattern in patterns:
        match = re.match(pattern, raw)
        if match:
            return match.group(1), raw[match.end():].strip(" ，,、")
    return "", raw


# --------------------------------------------------------------------------- #
# 指令
# --------------------------------------------------------------------------- #

@plugin.command("提醒")
async def remind(ctx: Context):
    """提醒 [时间] [内容]，例如：提醒 10分钟后 喝水"""
    args = (ctx.args or "").strip()
    if not args:
        await ctx.send("用法：提醒 10分钟后 喝水\n也支持：每天9点 / 明天8点 / 每周一7点")
        return True

    when_text, content = _split_time(args)
    if not when_text:
        await ctx.send("没看懂时间。试试「提醒 10分钟后 喝水」")
        return True

    when = parse_when(when_text)
    if not when:
        await ctx.send("这个时间我理解不了，换个说法？")
        return True

    task = plugin.bot.scheduler.add_prompt(
        name=f"提醒：{content[:20] or '未命名'}",
        prompt=content or "时间到了",
        scope=ctx.scope,
        cron=when.get("cron"),
        every=when.get("every"),
        delay=when.get("delay"),
    )
    if task is None:
        await ctx.send("创建失败，检查一下时间格式")
        return True

    await ctx.send(f"好，{when.get('label', when_text)} 提醒你：{content or '（没写内容）'}")
    return True


@plugin.command("任务列表", "提醒列表")
async def list_tasks(ctx: Context):
    """看看有哪些定时任务"""
    tasks = [t for t in plugin.bot.scheduler.tasks(include_internal=False)
             if str(t.get("payload", {}).get("scope", "")).startswith(
                 ctx.scope.split(":")[0] + ":" + str(ctx.group_id or ctx.user_id))]
    if not tasks:
        await ctx.send("没有待办提醒")
        return True
    lines = [f"{i + 1}. {t['name']} — 下次 {t['next_run_text']}"
             for i, t in enumerate(tasks[:10])]
    await ctx.send("待办：\n" + "\n".join(lines) + "\n\n用「取消任务 序号」删除")
    return True


@plugin.command("取消任务")
async def cancel_task(ctx: Context):
    """取消任务 [序号或ID]"""
    arg = (ctx.args or "").strip()
    tasks = [t for t in plugin.bot.scheduler.tasks(include_internal=False)
             if str(t.get("payload", {}).get("scope", "")) == ctx.scope]
    if not tasks:
        await ctx.send("这里没有待办")
        return True

    target = None
    if arg.isdigit() and 1 <= int(arg) <= len(tasks):
        target = tasks[int(arg) - 1]["id"]
    elif arg:
        target = next((t["id"] for t in tasks if t["id"] == arg), None)

    if target is None:
        await ctx.send("没找到这个任务")
        return True
    plugin.bot.scheduler.remove(target)
    await ctx.send("取消了")
    return True


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #

@plugin.tool("create_reminder", "创建定时提醒。当用户说「提醒我…」「每天…」时调用",
             permission="admin")
async def tool_reminder(ctx: Context, content: str, when: str) -> str:
    """content: 提醒的内容
    when: 时间描述，例如 10分钟后 / 明天8点 / 每天9点 / 每周一7点"""
    if ctx is None:
        return "没有上下文，无法创建提醒"

    parsed = parse_when(when)
    if not parsed:
        return f"时间「{when}」解析失败，请换一种说法"

    task = plugin.bot.scheduler.add_prompt(
        name=f"提醒：{content[:20]}",
        prompt=content,
        scope=ctx.scope,
        cron=parsed.get("cron"),
        every=parsed.get("every"),
        delay=parsed.get("delay"),
    )
    if task is None:
        return "创建失败"
    return f"已创建：{parsed.get('label', when)} 提醒「{content}」"


@plugin.tool("list_reminders", "列出当前对话的定时提醒")
async def tool_list(ctx: Context) -> str:
    if ctx is None:
        return "没有上下文"
    tasks = [t for t in plugin.bot.scheduler.tasks(include_internal=False)
             if t.get("payload", {}).get("scope") == ctx.scope]
    if not tasks:
        return "没有待办提醒"
    return "\n".join(f"- {t['name']}（下次 {t['next_run_text']}）" for t in tasks[:10])


@plugin.tool("cancel_reminder", "按序号取消当前对话的定时提醒")
async def tool_cancel(ctx: Context, index: int) -> str:
    """index: 列表里的序号，从 1 开始"""
    if ctx is None:
        return "没有上下文"
    tasks = [t for t in plugin.bot.scheduler.tasks(include_internal=False)
             if t.get("payload", {}).get("scope") == ctx.scope]
    if not (1 <= index <= len(tasks)):
        return "序号超出范围"
    plugin.bot.scheduler.remove(tasks[index - 1]["id"])
    return f"已取消：{tasks[index - 1]['name']}"
