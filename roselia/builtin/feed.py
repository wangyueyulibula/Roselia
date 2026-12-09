"""RSS / Atom 订阅推送。

给每个平台写专用监控，就要各自处理签名、cookie、风控，还得跟着改版修。
这里只做一个标准 RSS 读取器：任何平台只要能出 RSS（RSSHub 能覆盖绝大多数），
就能订阅。代码量小一个数量级，覆盖面反而更广。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import xml.etree.ElementTree as ET
from typing import Any

from roselia import Context, Plugin
from roselia.log import get_logger
from roselia.utils.http import http

log = get_logger("feed")

plugin = Plugin("feed", "RSS / Atom 订阅推送", version="1.0")

_ATOM = "{http://www.w3.org/2005/Atom}"
_SEEN_LIMIT = 60


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #

def _text(node: Any, *names: str) -> str:
    for name in names:
        child = node.find(name)
        if child is not None and (child.text or "").strip():
            return child.text.strip()
    return ""


def parse_feed(xml_text: str, limit: int = 5) -> tuple[str, list[dict[str, str]]]:
    """返回 (频道标题, [条目...])。RSS 2.0 与 Atom 都吃。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"不是合法的 XML：{exc}") from exc

    channel = root.find("channel")
    if channel is not None:  # RSS 2.0
        title = _text(channel, "title") or "未命名订阅"
        entries = []
        for item in channel.findall("item")[:limit]:
            entries.append({
                "title": _text(item, "title") or "(无标题)",
                "link": _text(item, "link") or _text(item, "guid"),
                "summary": _text(item, "description")[:300],
                "id": _text(item, "guid") or _text(item, "link") or _text(item, "title"),
            })
        return title, entries

    if root.tag.endswith("feed"):  # Atom
        title = _text(root, f"{_ATOM}title") or "未命名订阅"
        entries = []
        for entry in root.findall(f"{_ATOM}entry")[:limit]:
            link = ""
            for node in entry.findall(f"{_ATOM}link"):
                if node.get("rel") in (None, "alternate"):
                    link = node.get("href", "")
                    break
            entries.append({
                "title": _text(entry, f"{_ATOM}title") or "(无标题)",
                "link": link,
                "summary": _text(entry, f"{_ATOM}summary", f"{_ATOM}content")[:300],
                "id": _text(entry, f"{_ATOM}id") or link,
            })
        return title, entries

    raise ValueError("既不是 RSS 也不是 Atom")


# --------------------------------------------------------------------------- #
# 订阅管理
# --------------------------------------------------------------------------- #

def _feeds() -> list[dict[str, str]]:
    value = plugin.bot.memory.kv_get("rss:feeds", []) or []
    return [f for f in value if isinstance(f, dict) and f.get("url")]


def _save_feeds(feeds: list[dict[str, str]]) -> None:
    plugin.bot.memory.kv_set("rss:feeds", feeds)


def _seen(url: str) -> list[str]:
    return list(plugin.bot.memory.kv_get(f"rss:seen:{url}", []) or [])


def _mark_seen(url: str, ids: list[str]) -> None:
    merged = (ids + _seen(url))[:_SEEN_LIMIT]
    plugin.bot.memory.kv_set(f"rss:seen:{url}", merged)


@plugin.command("订阅")
async def subscribe(ctx: Context):
    """订阅 [RSS 地址]"""
    url = (ctx.args or "").strip()
    if not url.startswith("http"):
        await ctx.send("给个 RSS 地址，比如：\n订阅 https://rsshub.app/bilibili/user/dynamic/2")
        return True

    feeds = _feeds()
    if any(f["url"] == url for f in feeds):
        await ctx.send("这个已经订阅了")
        return True

    try:
        xml_text = await http.get_text(url)
        title, entries = parse_feed(xml_text, limit=1)
    except Exception as exc:
        await ctx.send(f"读不了这个订阅：{exc}")
        return True

    scope = ctx.scope
    feeds.append({"url": url, "scope": scope, "title": title})
    _save_feeds(feeds)
    _mark_seen(url, [e["id"] for e in entries])
    await ctx.send(f"订阅好了：{title}\n有新内容我会发到这儿")
    return True


@plugin.command("退订")
async def unsubscribe(ctx: Context):
    """退订 [RSS 地址或序号]"""
    arg = (ctx.args or "").strip()
    feeds = _feeds()
    if not feeds:
        await ctx.send("还没订阅任何东西")
        return True

    if arg.isdigit():
        index = int(arg) - 1
        if 0 <= index < len(feeds):
            removed = feeds.pop(index)
            _save_feeds(feeds)
            await ctx.send(f"退订了：{removed.get('title') or removed['url']}")
            return True

    remaining = [f for f in feeds if f["url"] != arg]
    if len(remaining) == len(feeds):
        await ctx.send("没找到这个订阅")
        return True
    _save_feeds(remaining)
    await ctx.send("退订完成")
    return True


@plugin.command("订阅列表")
async def list_feeds(ctx: Context):
    """看看订阅了什么"""
    feeds = _feeds()
    if not feeds:
        await ctx.send("还没订阅任何东西")
        return True
    lines = [f"{i + 1}. {f.get('title') or f['url']}" for i, f in enumerate(feeds[:20])]
    await ctx.send("当前订阅：\n" + "\n".join(lines))
    return True


@plugin.tool("subscribe_rss", "帮当前对话订阅一个 RSS 地址", permission="admin")
async def tool_subscribe(ctx: Context, url: str) -> str:
    """url: RSS 或 Atom 地址"""
    if ctx is None:
        return "没有上下文"
    # 订阅会写全局 feeds 列表、并让机器人主动往群里推消息，不能让普通成员随意加
    if not (ctx.is_master or ctx.is_admin or ctx.is_group_admin):
        return "订阅需要管理员权限"
    try:
        xml_text = await http.get_text(url)
        title, entries = parse_feed(xml_text, limit=1)
    except Exception as exc:
        return f"订阅失败：{exc}"
    feeds = _feeds()
    if not any(f["url"] == url for f in feeds):
        feeds.append({"url": url, "scope": ctx.scope, "title": title})
        _save_feeds(feeds)
        _mark_seen(url, [e["id"] for e in entries])
    return f"已订阅 {title}"


# --------------------------------------------------------------------------- #
# 轮询
# --------------------------------------------------------------------------- #

async def _check_once() -> None:
    feeds = _feeds()
    if not feeds:
        return

    for feed in feeds:
        url = feed["url"]
        scope = feed.get("scope", "")
        if not scope:
            continue
        try:
            xml_text = await http.get_text(url)
            title, entries = parse_feed(xml_text, limit=6)
        except Exception as exc:
            log.debug("订阅拉取失败 %s：%s", url, exc)
            continue

        seen = set(_seen(url))
        fresh = [e for e in entries if e["id"] and e["id"] not in seen]
        if not fresh:
            continue

        _mark_seen(url, [e["id"] for e in fresh])
        # 首次运行只记录不推送，避免开机刷屏
        if not seen:
            continue

        kind, _, target = scope.partition(":")
        try:
            target_id = int(target)
        except ValueError:
            continue

        for entry in reversed(fresh[:3]):
            text = f"【{title}】{entry['title']}\n{entry['link']}"
            if kind == "group":
                await plugin.bot.send_group(target_id, text)
            else:
                await plugin.bot.send_private(target_id, text)


@plugin.on_startup
async def _start_poller():
    if not plugin.bot.config.get("features.rss.enable", True):
        return
    interval = max(60, int(plugin.bot.config.get("features.rss.interval", 300)))

    async def loop():
        await asyncio.sleep(20)
        while True:
            try:
                await _check_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("订阅轮询异常")
            await asyncio.sleep(interval)

    asyncio.create_task(loop(), name="feed-poller")
    log.info("订阅轮询已启动（每 %d 秒）", interval)
