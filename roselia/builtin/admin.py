"""群管理：禁言、踢人、撤回、欢迎语、关键词自动回复、反刷屏。

权限统一走 ``_guard``：主人 > 管理员 > 群管理。少写一堆 if。
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict, deque
from typing import Any

import yaml

from roselia import (
    At, Context, GroupIncreaseEvent, GroupMessageEvent, Plugin, Text,
)
from roselia.log import get_logger

log = get_logger("admin")

plugin = Plugin("admin", "群管理：禁言 / 踢人 / 欢迎 / 词库 / 反刷屏", version="1.0", priority=5)

_spam: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=20))

_DURATION_UNITS = {"s": 1, "秒": 1, "m": 60, "分": 60, "h": 3600, "小时": 3600, "d": 86400, "天": 86400}


# --------------------------------------------------------------------------- #
# 权限
# --------------------------------------------------------------------------- #

def _guard(ctx: Context) -> bool:
    """群管理动作的统一闸门。

    - 主人：任何场景都放行（但群内动作仍要求 ``ctx.group_id``，见 ``_need_group``）
    - 管理员（``bot.admins`` 名单）：同样放行
    - 群管理：**必须**在群里，且 role 是 owner/admin
    """
    if ctx.is_master or ctx.is_admin:
        return True
    if ctx.is_group and ctx.is_group_admin:
        return True
    return False


async def _need_group(ctx: Context) -> bool:
    """群内动作的前置检查：私聊里没有群上下文，不能猜一个群去执行。"""
    if ctx.group_id:
        return True
    await ctx.send("这个要在群里用")
    return False


async def _deny(ctx: Context) -> bool:
    await ctx.send("这个只有管理员能用")
    return True


def _can_act_on(ctx: Context, target: int) -> bool:
    """越级保护：群管理不能对主人、管理员或另一个群管理动手。"""
    if ctx.is_master:
        return True
    if plugin.bot.config.is_master(target) or plugin.bot.config.is_admin(target):
        return False
    return True


def _target(ctx: Context) -> int | None:
    """从 @ 或参数里取目标 QQ。"""
    for seg in ctx.chain.ats:
        qq = str(seg.data.get("qq", ""))
        if qq not in ("0", "all", ""):
            return int(qq)
    match = re.search(r"\d{5,12}", ctx.args or "")
    return int(match.group()) if match else None


def _duration(text: str, default: int = 600) -> int:
    """解析 ``10m`` / ``1小时`` / ``30`` 这类时长。"""
    match = re.search(r"(\d+)\s*(s|秒|m|分|h|小时|d|天)?", text or "")
    if not match:
        return default
    value = int(match.group(1))
    unit = match.group(2) or "m"
    return min(value * _DURATION_UNITS.get(unit, 60), 30 * 86400)


# --------------------------------------------------------------------------- #
# 管理动作
# --------------------------------------------------------------------------- #

@plugin.command("禁言", "口球")
async def mute(ctx: Context):
    """禁言 @某人 [时长，如 10m]"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    target = _target(ctx)
    if not target:
        await ctx.send("要禁言谁？@ 一下或者给个 QQ 号")
        return True
    if target == ctx.user_id:
        await ctx.send("别禁自己啊")
        return True
    if not _can_act_on(ctx, target):
        await ctx.send("这个人权限比你高，动不了")
        return True
    seconds = _duration(ctx.args, 600)
    ok = await plugin.bot.mute(ctx.group_id, target, seconds)
    if ok:
        minutes = max(1, seconds // 60)
        await ctx.send([At(target), f" 已被禁言 {minutes} 分钟"])
    else:
        await ctx.send("禁言失败，可能权限不够")
    return True


@plugin.command("解禁", "解除禁言")
async def unmute(ctx: Context):
    """解除禁言 @某人"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    target = _target(ctx)
    if not target:
        await ctx.send("要解禁谁？")
        return True
    ok = await plugin.bot.unmute(ctx.group_id, target)
    await ctx.send([At(target), " 已解除禁言"] if ok else "操作失败")
    return True


@plugin.command("踢人", "踢了")
async def kick(ctx: Context):
    """踢出群 @某人"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    target = _target(ctx)
    if not target:
        await ctx.send("要踢谁？")
        return True
    if not _can_act_on(ctx, target):
        await ctx.send("这个人权限比你高，动不了")
        return True
    ok = await plugin.bot.kick(ctx.group_id, target, reject="拉黑" in (ctx.args or ""))
    await ctx.send("已处理" if ok else "踢人失败")
    return True


@plugin.command("撤回")
async def recall(ctx: Context):
    """撤回消息（回复要撤回的那条）"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    message_id = ctx.event.reply_id or 0
    if not message_id:
        await ctx.send("先回复要撤回的那条消息")
        return True
    ok = await plugin.bot.recall(int(message_id))
    await ctx.send("撤了" if ok else "撤回失败")
    return True


@plugin.command("改名片")
async def set_card(ctx: Context):
    """改名片 @某人 新名字"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    target = _target(ctx)
    if not target:
        await ctx.send("要改谁？")
        return True
    card = re.sub(r"\[CQ:[^\]]+\]", "", ctx.args or "")
    card = re.sub(r"\d{5,12}", "", card).strip()
    ok = await plugin.bot.set_card(ctx.group_id, target, card)
    await ctx.send("改好了" if ok else "改名片失败")
    return True


# --------------------------------------------------------------------------- #
# 欢迎语
# --------------------------------------------------------------------------- #

@plugin.command("设置欢迎")
async def set_welcome(ctx: Context):
    """设置欢迎语 内容里用 {name} 代表新人"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    text = ctx.args.strip()
    if not text:
        await ctx.send("用法：设置欢迎 欢迎 {name} 加入！")
        return True
    plugin.bot.memory.kv_set(f"welcome:{ctx.group_id}", text)
    await ctx.send("欢迎语已保存")
    return True


@plugin.command("关闭欢迎")
async def disable_welcome(ctx: Context):
    """关闭本群欢迎语"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    plugin.bot.memory.kv_set(f"welcome:{ctx.group_id}", "")
    await ctx.send("已关闭欢迎语")
    return True


@plugin.on(GroupIncreaseEvent, priority=5)
async def on_join(ctx: Context):
    group_id = getattr(ctx.event, "group_id", 0)
    template = plugin.bot.memory.kv_get(f"welcome:{group_id}", "") or \
        plugin.bot.memory.kv_get("welcome:default", "")
    if not template:
        return False

    user_id = getattr(ctx.event, "user_id", 0)
    name = str(user_id)
    info = await plugin.bot.get_member_info(group_id, user_id)
    if info:
        name = info.get("card") or info.get("nickname") or name

    text = str(template).replace("{name}", name).replace("{group}", str(group_id))
    await plugin.bot.send_group(group_id, [At(user_id), " ", text])
    return True


# --------------------------------------------------------------------------- #
# 关键词自动回复
# --------------------------------------------------------------------------- #

def _reply_file() -> str:
    return plugin.bot.config.path_of(
        str(plugin.bot.config.get("features.auto_reply.file", "data/replies.yaml"))
    )


def _load_replies() -> dict[str, str]:
    path = _reply_file()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = yaml.safe_load(fp) or {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("词库读取失败：%s", exc)
        return {}


def _save_replies(data: dict[str, str]) -> None:
    path = _reply_file()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        yaml.safe_dump(data, fp, allow_unicode=True, sort_keys=False)


@plugin.command("加词")
async def add_reply(ctx: Context):
    """加词 关键词=回复内容"""
    if not _guard(ctx):
        return await _deny(ctx)
    if "=" not in (ctx.args or ""):
        await ctx.send("格式：加词 关键词=回复内容")
        return True
    key, _, value = ctx.args.partition("=")
    key, value = key.strip(), value.strip()
    if not key or not value:
        await ctx.send("关键词和回复都不能为空")
        return True
    data = _load_replies()
    data[key] = value
    _save_replies(data)
    await ctx.send(f"记住了：{key} → {value}")
    return True


@plugin.command("删词")
async def del_reply(ctx: Context):
    """删词 关键词"""
    if not _guard(ctx):
        return await _deny(ctx)
    key = ctx.args.strip()
    data = _load_replies()
    if key not in data:
        await ctx.send("没有这个词")
        return True
    data.pop(key)
    _save_replies(data)
    await ctx.send("删掉了")
    return True


@plugin.command("词库")
async def list_replies(ctx: Context):
    """看看有哪些自动回复"""
    data = _load_replies()
    if not data:
        await ctx.send("词库是空的，用「加词 关键词=回复」加一条")
        return True
    lines = [f"{k} → {v[:30]}" for k, v in list(data.items())[:20]]
    await ctx.send("现有词条：\n" + "\n".join(lines))
    return True


@plugin.on(GroupMessageEvent, priority=-2)
async def auto_reply(ctx: Context):
    if not plugin.bot.config.get("features.auto_reply.enable", True):
        return False
    data = _load_replies()
    if not data:
        return False
    text = ctx.pure_text
    if not text:
        return False
    for key, value in data.items():
        if key and key in text:
            await ctx.send(value)
            return True
    return False


# --------------------------------------------------------------------------- #
# 反刷屏
# --------------------------------------------------------------------------- #

@plugin.on(GroupMessageEvent, priority=-3)
async def anti_spam(ctx: Context):
    memory = plugin.bot.memory
    if not memory.kv_get(f"antispam:{ctx.group_id}", False):
        return False
    if ctx.is_master or ctx.is_group_admin:
        return False

    key = (ctx.group_id, ctx.user_id)
    now = time.time()
    bucket = _spam[key]
    bucket.append(now)
    recent = [t for t in bucket if now - t <= 10]
    if len(recent) < 8:
        return False

    bucket.clear()
    await plugin.bot.mute(ctx.group_id, ctx.user_id, 120)
    await ctx.send([At(ctx.user_id), " 刷屏了，歇两分钟"])
    return True


@plugin.command("开启防刷屏")
async def enable_antispam(ctx: Context):
    """开启本群反刷屏"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    plugin.bot.memory.kv_set(f"antispam:{ctx.group_id}", True)
    await ctx.send("已开启：10 秒内超过 8 条会被禁言 2 分钟")
    return True


@plugin.command("关闭防刷屏")
async def disable_antispam(ctx: Context):
    """关闭本群反刷屏"""
    if not _guard(ctx):
        return await _deny(ctx)
    if not await _need_group(ctx):
        return True
    plugin.bot.memory.kv_set(f"antispam:{ctx.group_id}", False)
    await ctx.send("已关闭")
    return True


# --------------------------------------------------------------------------- #
# 黑名单（进程内，落库）
# --------------------------------------------------------------------------- #

@plugin.command("拉黑")
async def block_user(ctx: Context):
    """拉黑 @某人（不再响应他的指令）"""
    if not ctx.is_master:
        await ctx.send("只有主人能用")
        return True
    target = _target(ctx)
    if not target:
        await ctx.send("要拉黑谁？")
        return True
    blocked = set(plugin.bot.memory.kv_get("blocked_users", []) or [])
    blocked.add(int(target))
    plugin.bot.memory.kv_set("blocked_users", sorted(blocked))
    await ctx.send(f"已拉黑 {target}")
    return True


@plugin.command("解除拉黑")
async def unblock_user(ctx: Context):
    """解除拉黑 @某人"""
    if not ctx.is_master:
        await ctx.send("只有主人能用")
        return True
    target = _target(ctx)
    blocked = set(plugin.bot.memory.kv_get("blocked_users", []) or [])
    blocked.discard(int(target or 0))
    plugin.bot.memory.kv_set("blocked_users", sorted(blocked))
    await ctx.send("解除了")
    return True


@plugin.on_startup
async def _install_filter():
    """把黑名单挂到总线的中间件上，比每个插件自己判断干净。"""
    bot = plugin.bot

    def filter_event(event):
        if getattr(event, "post_type", "") != "message":
            return True
        user_id = getattr(event, "user_id", 0)
        if not user_id:
            return True
        blocked = bot.memory.kv_get("blocked_users", []) or []
        return int(user_id) not in {int(b) for b in blocked}

    bot.bus.middleware(filter_event)
    log.info("黑名单中间件已挂载")
