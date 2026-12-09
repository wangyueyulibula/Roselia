"""群聊娱乐：骰子、猜拳、抽签、猜数字、复读。

没有图片渲染、没有外部素材依赖 —— 这些功能的价值在互动节奏，
不在贴图。
"""

from __future__ import annotations

import random
from typing import Any

from roselia import At, Context, Dice, GroupMessageEvent, Plugin, Rps
from roselia.log import get_logger

log = get_logger("fun")

plugin = Plugin("fun", "群聊娱乐：骰子 / 猜拳 / 抽签 / 猜数字", version="1.0")

_games: dict[int, dict[str, Any]] = {}


@plugin.command("骰子", "roll")
async def roll(ctx: Context):
    """掷骰子 [面数]"""
    sides = 6
    if (ctx.args or "").strip().isdigit():
        sides = max(2, min(int(ctx.args.strip()), 1000))
    await ctx.send(f"🎲 {random.randint(1, sides)}（1-{sides}）")
    return True


@plugin.command("猜拳", "rps")
async def rps(ctx: Context):
    """猜拳 石头/剪刀/布"""
    choice = (ctx.args or "").strip()
    mapping = {"石头": "石头", "剪刀": "剪刀", "布": "布",
               "rock": "石头", "scissors": "剪刀", "paper": "布"}
    if choice not in mapping:
        await ctx.send("出石头、剪刀还是布？")
        return True

    mine = random.choice(["石头", "剪刀", "布"])
    beats = {"石头": "剪刀", "剪刀": "布", "布": "石头"}
    player = mapping[choice]
    if player == mine:
        verdict = "平了"
    elif beats[player] == mine:
        verdict = "你赢了"
    else:
        verdict = "我赢了"
    await ctx.send(f"你出{player}，我出{mine} —— {verdict}")
    return True


@plugin.command("抽签", "抽一个")
async def lottery(ctx: Context):
    """随机抽一位群友"""
    if not ctx.is_group:
        await ctx.send("群里才能抽人")
        return True

    members = await plugin.bot.call_api(
        "get_group_member_list", group_id=ctx.group_id
    ) or []
    if not members:
        await ctx.send("拿不到群成员列表，可能是协议端没开这个接口")
        return True

    candidates = [m for m in members if int(m.get("user_id", 0)) != plugin.bot.id]
    if not candidates:
        await ctx.send("群里没人可抽")
        return True

    picked = random.choice(candidates)
    name = picked.get("card") or picked.get("nickname") or picked.get("user_id")
    await ctx.send([f"抽到的是：", At(picked["user_id"]), f"（{name}）"])
    return True


@plugin.command("猜数字")
async def guess_start(ctx: Context):
    """开始一局猜数字（1-100）"""
    if not ctx.is_group:
        await ctx.send("群里玩比较有意思")
        return True
    if ctx.group_id in _games:
        await ctx.send("这局还没结束呢，直接猜就行")
        return True
    _games[ctx.group_id] = {
        "answer": random.randint(1, 100),
        "tries": 0,
        "started_by": ctx.user_id,
    }
    await ctx.send("1-100，猜一个数，直接发数字就行")
    return True


@plugin.command("结束游戏")
async def guess_stop(ctx: Context):
    """结束猜数字"""
    if _games.pop(ctx.group_id, None) is None:
        await ctx.send("现在没在玩")
    else:
        await ctx.send("结束了")
    return True


@plugin.on(GroupMessageEvent, priority=-1)
async def guess_listener(ctx: Context):
    game = _games.get(ctx.group_id)
    if game is None:
        return False
    text = (ctx.pure_text or "").strip()
    if not text.isdigit():
        return False

    number = int(text)
    game["tries"] += 1
    answer = game["answer"]

    if number == answer:
        _games.pop(ctx.group_id, None)
        await ctx.send(f"对了，就是 {answer}！一共猜了 {game['tries']} 次")
        return True
    if number < answer:
        await ctx.send("小了")
    else:
        await ctx.send("大了")

    if game["tries"] >= 12:
        _games.pop(ctx.group_id, None)
        await ctx.send(f"猜太多次了，答案是 {answer}")
    return True


@plugin.command("复读")
async def repeat(ctx: Context):
    """复读 [内容]"""
    text = (ctx.args or "").strip()
    if not text:
        await ctx.send("复读什么？")
        return True
    await ctx.send(text[:500])
    return True


@plugin.tool("roll_dice", "掷一个骰子并返回点数")
async def tool_dice(sides: int = 6) -> str:
    """sides: 骰子面数，默认 6"""
    return f"掷出了 {random.randint(1, max(2, sides))} 点（{sides} 面骰）"


@plugin.tool("draw_lots", "在群里随机抽一个人")
async def tool_lottery(ctx: Context) -> str:
    if ctx is None or not ctx.is_group:
        return "只能在群里抽"
    members = await plugin.bot.call_api("get_group_member_list", group_id=ctx.group_id) or []
    candidates = [m for m in members if int(m.get("user_id", 0)) != plugin.bot.id]
    if not candidates:
        return "群里没人"
    picked = random.choice(candidates)
    return f"抽到了 {picked.get('card') or picked.get('nickname')}（{picked['user_id']}）"
