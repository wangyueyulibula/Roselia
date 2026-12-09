"""基础功能：帮助菜单、天气、塔罗、运势、点歌。

全部是「一条命令换一段文字」的低成本功能，不做图片渲染。
绘图菜单好看，但代价是几十个模板文件加 Pillow/cairo 依赖；
纯文本信息密度更高，也更好维护。
"""

from __future__ import annotations

import random
import time
from typing import Any

from roselia import Context, Image, Music, Plugin
from roselia.log import get_logger
from roselia.utils.http import http

log = get_logger("basic")

plugin = Plugin("basic", "基础功能：菜单 / 天气 / 塔罗 / 运势 / 点歌", version="1.0")


# --------------------------------------------------------------------------- #
# 菜单
# --------------------------------------------------------------------------- #

@plugin.command("帮助", "菜单", "help", "/help")
async def help_menu(ctx: Context):
    """查看功能列表"""
    bot = plugin.bot
    lines: list[str] = [f"我是 {bot.name}，会用这些："]
    seen_hints: set[str] = set()
    blocks = 0

    for plugin_info in bot.plugins.describe():
        if not plugin_info.get("enabled") or plugin_info["name"] == "chat":
            continue
        instance = bot.plugins.get(plugin_info["name"])
        if instance is None or not instance.commands:
            continue

        # 别名共用同一个函数 → 同一个 docstring，去重后每个功能只出现一次
        hints: list[str] = []
        for name, hint in instance.commands:
            text = (hint or name).strip()
            if text in seen_hints:
                continue
            seen_hints.add(text)
            hints.append(text)

        if not hints:
            continue
        blocks += 1
        title = plugin_info.get("description") or plugin_info["name"]
        lines.append(f"\n【{title.split('：')[0]}】")
        lines.extend(f"  {h}" for h in hints[:12])
        if len(hints) > 12:
            lines.append(f"  …还有 {len(hints) - 12} 个")

    lines.append("\n直接 @ 我 或者私聊就能聊天。")
    lines.append("指令都可以加 / 前缀，例如 /天气 北京")
    await ctx.send("\n".join(lines))
    return True


# --------------------------------------------------------------------------- #
# 天气
# --------------------------------------------------------------------------- #

@plugin.command("天气", "查天气")
async def weather(ctx: Context):
    """查天气 [城市]"""
    city = ctx.args.strip() or _saved_city(ctx.user_id)
    if not city:
        await ctx.send("要查哪儿？比如：天气 杭州")
        return True

    api = str(plugin.bot.config.get("features.weather.api",
                                    "https://wttr.in/{city}?format=j1&lang=zh"))
    url = api.replace("{city}", city)
    try:
        data = await http.get_json(url)
    except Exception as exc:
        log.warning("天气查询失败：%s", exc)
        data = None

    if not data or "current_condition" not in data:
        await ctx.send("没查到，换个城市名试试（用英文或拼音更准）")
        return True

    current = data["current_condition"][0]
    area = city
    try:
        area = data["nearest_area"][0]["areaName"][0]["value"] or city
    except (KeyError, IndexError, TypeError):
        pass

    desc = current.get("lang_zh", [{}])[0].get("value") if current.get("lang_zh") else None
    if not desc:
        desc = (current.get("weatherDesc") or [{}])[0].get("value", "")
    temp = current.get("temp_C", "?")
    feels = current.get("FeelsLikeC", "?")
    humidity = current.get("humidity", "?")
    wind = current.get("windspeedKmph", "?")
    wind_dir = current.get("winddir16Point", "")

    lines = [f"{area}：{desc}，{temp}℃（体感 {feels}℃）",
             f"湿度 {humidity}%，{wind_dir} 风 {wind} km/h"]
    try:
        today = data["weather"][0]
        lines.append(f"今天 {today['mintempC']}~{today['maxtempC']}℃")
        chance = today["hourly"][4].get("chanceofrain", "0")
        lines.append(f"降水概率约 {chance}%")
    except (KeyError, IndexError):
        pass

    await ctx.send("\n".join(lines))
    return True


def _saved_city(user_id: int) -> str:
    try:
        return str(plugin.bot.memory.kv_get(f"city:{user_id}", "") or "")
    except Exception:
        return ""


@plugin.command("设置城市", "改城市")
async def set_city(ctx: Context):
    """设置城市 [城市名]"""
    city = ctx.args.strip()
    if not city:
        await ctx.send("用法：设置城市 杭州")
        return True
    plugin.bot.memory.kv_set(f"city:{ctx.user_id}", city)
    await ctx.send(f"好，以后查天气默认用「{city}」")
    return True


@plugin.tool("get_weather", "查询指定城市的实时天气")
async def tool_weather(ctx: Context, city: str) -> str:
    """city: 城市名，例如 北京 / Shanghai"""
    api = str(plugin.bot.config.get("features.weather.api",
                                    "https://wttr.in/{city}?format=j1&lang=zh"))
    data = await http.get_json(api.replace("{city}", city))
    if not data or "current_condition" not in data:
        return f"没查到 {city} 的天气"
    current = data["current_condition"][0]
    desc = (current.get("weatherDesc") or [{}])[0].get("value", "")
    return (f"{city}：{desc}，{current.get('temp_C')}℃，"
            f"体感 {current.get('FeelsLikeC')}℃，湿度 {current.get('humidity')}%")


# --------------------------------------------------------------------------- #
# 塔罗
# --------------------------------------------------------------------------- #

_TAROT = [
    ("愚者", "新的开始，凭直觉走，别想太多", "莽撞，准备不足"),
    ("魔术师", "你手里其实有资源，主动出手", "眼高手低，光说不做"),
    ("女祭司", "先观察，答案在沉默里", "自我怀疑，信息藏着没说"),
    ("皇后", "丰盛、滋养，适合照顾关系", "过度依赖，被消耗"),
    ("皇帝", "立规矩，用结构解决问题", "控制欲，僵化"),
    ("教皇", "找个懂的人请教，按套路来", "教条，听不进新东西"),
    ("恋人", "要做选择，跟随真心", "摇摆不定，逃避选择"),
    ("战车", "定好方向就冲，别犹豫", "方向错了，越努力越远"),
    ("力量", "温柔地坚持，比硬碰硬有用", "内耗，自我怀疑"),
    ("隐者", "独处一会儿，自己想清楚", "封闭太久，拒绝求助"),
    ("命运之轮", "局势在转，抓住窗口期", "重复同样的坑"),
    ("正义", "讲道理、摆事实，会有公正结果", "偏袒，双标"),
    ("倒吊人", "换个角度，暂时不动也是策略", "白等，无意义的牺牲"),
    ("死神", "该结束的让它结束", "抓着不放，拖延"),
    ("节制", "找平衡，别走极端", "失衡，过犹不及"),
    ("恶魔", "看清欲望，别被绑住", "沉溺，明知故犯"),
    ("塔", "有突变，别硬撑", "恐惧变化，死守危楼"),
    ("星星", "有希望，慢慢来", "期待落空，失去信心"),
    ("月亮", "信息不明，别急着下结论", "自欺，情绪化"),
    ("太阳", "顺利，可以放开做", "过度乐观，忽略细节"),
    ("审判", "该复盘了，会有定论", "逃避责任"),
    ("世界", "一个阶段圆满收尾", "差一步，未完成"),
]


@plugin.command("塔罗", "抽塔罗")
async def tarot(ctx: Context):
    """抽一张塔罗牌"""
    name, upright, reversed_ = random.choice(_TAROT)
    reversed_flag = random.random() < 0.35
    meaning = reversed_ if reversed_flag else upright
    position = "逆位" if reversed_flag else "正位"
    await ctx.send(f"【{name}·{position}】\n{meaning}")
    return True


# --------------------------------------------------------------------------- #
# 今日运势
# --------------------------------------------------------------------------- #

_LEVELS = [
    ("大凶", "今天适合躺平，别做决定", 3),
    ("小凶", "有点背，凡事慢半拍", 10),
    ("平", "不好不坏，正常过日子", 30),
    ("小吉", "有些小确幸", 30),
    ("中吉", "事情比预想的顺", 20),
    ("大吉", "今天可以大胆一点", 7),
]


@plugin.command("运势", "今日运势")
async def fortune(ctx: Context):
    """看看今天的运势"""
    seed = f"{ctx.user_id}-{time.strftime('%Y%m%d')}"
    rng = random.Random(seed)
    roll = rng.randint(1, 100)
    acc = 0
    level, advice, _ = _LEVELS[-1]
    for name, tip, weight in _LEVELS:
        acc += weight
        if roll <= acc:
            level, advice = name, tip
            break
    lucky = rng.randint(1, 99)
    await ctx.send(f"【{level}】{advice}\n幸运数字：{lucky}")
    return True


# --------------------------------------------------------------------------- #
# 点歌
# --------------------------------------------------------------------------- #

@plugin.command("点歌")
async def pick_music(ctx: Context):
    """点歌 [歌名]"""
    keyword = ctx.args.strip()
    if not keyword:
        await ctx.send("想听什么？比如：点歌 晴天")
        return True

    song = await _search_song(keyword)
    if song is None:
        await ctx.send(f"没找到《{keyword}》，去网易云搜一下吧：\n"
                       f"https://music.163.com/#/search/m/?s={keyword}")
        return True

    await ctx.send(Music(id=song["id"], type="163"))
    return True


async def _search_song(keyword: str) -> dict[str, Any] | None:
    """网易云搜索（免登录接口，失败就返回 None）。"""
    try:
        data = await http.get_json(
            "https://music.163.com/api/search/get/web",
            params={"s": keyword, "type": 1, "limit": 1, "offset": 0},
            headers={"Referer": "https://music.163.com/"},
        )
        songs = ((data or {}).get("result") or {}).get("songs") or []
        if songs:
            return {"id": songs[0]["id"], "name": songs[0].get("name", keyword)}
    except Exception as exc:
        log.debug("点歌失败：%s", exc)
    return None


@plugin.tool("search_song", "搜索歌曲并返回歌曲 ID，用于点歌")
async def tool_song(keyword: str) -> str:
    """keyword: 歌名或歌手"""
    song = await _search_song(keyword)
    return f"{song['name']}（id={song['id']}）" if song else "没找到"


# --------------------------------------------------------------------------- #
# 杂项
# --------------------------------------------------------------------------- #

@plugin.command("ping", "/ping")
async def ping(ctx: Context):
    """测试是否在线"""
    started = time.perf_counter()
    await ctx.send("在")
    log.debug("ping 往返 %.0fms", (time.perf_counter() - started) * 1000)
    return True


@plugin.command("随机图", "来张图")
async def random_image(ctx: Context):
    """随机来一张二次元图"""
    try:
        data = await http.get_json("https://api.lolicon.app/setu/v2?num=1&r18=0")
        items = (data or {}).get("data") or []
        if not items:
            raise ValueError("空结果")
        url = items[0]["urls"]["original"]
        await ctx.send([Image(url=url), f"\n{items[0].get('title', '')}"])
    except Exception as exc:
        log.debug("随机图失败：%s", exc)
        await ctx.send("图源没响应，等会儿再试")
    return True
