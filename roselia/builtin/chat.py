"""AI 对话：触发、上下文、记忆、工具调用。

设计上刻意压到最小：

- **上下文**用内存环形缓冲 + 落库双写。群里的闲聊只进内存，只有机器人真正
  参与过的对话才持久化 —— 否则一个热闹的群一天就能把库灌满。
- **记忆**分三层但只有一个入口：事实（facts）、印象（impression）、检索（RAG）。
- **工具**直接复用全局注册表，插件不用自己维护导入表。
"""

from __future__ import annotations

import asyncio
import random
import time
from collections import defaultdict, deque
from typing import Any

from roselia import (
    At, Context, GroupMessageEvent, Image, Message, MessageEvent, Plugin,
    PrivateMessageEvent, Text,
)
from roselia.llm.agent import Agent
from roselia.memory import Curator, SessionStore
from roselia.log import get_logger

log = get_logger("chat")

plugin = Plugin("chat", "AI 对话（记忆 + 工具调用）", version="1.0", priority=-1)

_bot: Any = None
_session: SessionStore | None = None
_curator: Curator | None = None
_agent: Agent | None = None

_buffers: dict[str, deque] = defaultdict(lambda: deque(maxlen=40))
_preloaded: set[str] = set()
_fact_counter: dict[int, int] = defaultdict(int)
_group_names: dict[int, str] = {}

_FACT_EVERY = 6  # 每聊这么多轮抽一次事实

_BASE_RULES = """\
【说话方式】
- 像真人在群里聊天：短句、口语、可以用「嗯」「啊这」「草」这类语气词。
- 不要用列表、不要用 Markdown、不要分点说明，除非对方明确要求。
- 一次回复一般一到三句，最多不超过六十字；被问到需要展开的问题时才多说。
- 不要自称 AI、助手、模型，也不要提「根据我的训练数据」。
- 不知道就说不知道，别硬编。别人问你有没有记忆，就说记得什么、不记得什么。
"""


def _cfg(key: str, default: Any = None) -> Any:
    return _bot.config.get(key, default)


# --------------------------------------------------------------------------- #
# 上下文
# --------------------------------------------------------------------------- #

def _ambient(scope: str) -> deque:
    """取某个会话的滚动上下文；首次访问时从库里回填。"""
    if scope not in _preloaded:
        _preloaded.add(scope)
        try:
            rows = _bot.memory.history(scope, limit=int(_cfg("chat.context.window", 24)))
            for row in rows:
                role = "assistant" if row.get("role") == "assistant" else "user"
                _buffers[scope].append((role, str(row.get("content") or "")))
        except Exception:
            pass
    return _buffers[scope]


def _observe(ctx: Context) -> None:
    """未触发时也把消息放进滚动上下文，这样插话不会前言不搭后语。"""
    if not ctx.pure_text.strip():
        return
    _ambient(ctx.scope).append(("user", f"{ctx.nickname}：{ctx.pure_text}"))


def _build_messages(ctx: Context, user_content: Any, query_text: str) -> list[Message]:
    system = _system_prompt(ctx, query_text)
    messages = [Message(role="system", content=system)]

    window = int(_cfg("chat.context.window", 24))
    for role, content in list(_buffers[ctx.scope])[-window:]:
        messages.append(Message(role=role, content=content))

    messages.append(Message(role="user", content=user_content))
    return messages


def _system_prompt(ctx: Context, query_text: str) -> str:
    config = _bot.config
    persona = str(config.get("llm.persona", "")).replace("{bot_name}", _bot.name)

    parts = [persona.strip(), _BASE_RULES]

    now = time.strftime("%Y-%m-%d %H:%M %A", time.localtime())
    parts.append(f"【现在】{now}")

    if ctx.is_group:
        group_name = _group_names.get(ctx.group_id)
        place = f"群 {group_name}（{ctx.group_id}）" if group_name else f"群 {ctx.group_id}"
        parts.append(f"【场景】你在{place}里聊天，当前说话的人是「{ctx.nickname}」。")
    else:
        parts.append(f"【场景】你和「{ctx.nickname}」在私聊。")

    # 长期事实
    try:
        facts = _bot.memory.facts(ctx.user_id, limit=12)
        if facts:
            parts.append("【你记得关于他的事】\n" + "\n".join(f"- {f}" for f in facts))
    except Exception:
        pass

    # 对当前用户 / 当前群的印象
    try:
        impression = _bot.memory.impression(ctx.user_id, "user")
        if impression:
            parts.append(f"【你对他的印象】{impression}")
        if ctx.is_group:
            group_impression = _bot.memory.impression(ctx.group_id, "group")
            if group_impression:
                parts.append(f"【你对这个群的印象】{group_impression}")
    except Exception:
        pass

    # 相关历史
    if _cfg("memory.rag.enable", True) and query_text.strip():
        try:
            hits = _bot.memory.search(query_text, top_k=int(_cfg("memory.rag.top_k", 4)))
            lines = [f"- {h['content'][:120]}" for h in hits
                     if h.get("content") and h["content"][:20] not in query_text]
            if lines:
                parts.append("【可能相关的旧对话】\n" + "\n".join(lines[:4]))
        except Exception:
            pass

    if _cfg("chat.tools.enable", True):
        parts.append("【工具】需要查天气、抽塔罗、定时提醒、记事情时，直接调用工具，不要凭空回答。")

    return "\n\n".join(p for p in parts if p)


# --------------------------------------------------------------------------- #
# 触发判断
# --------------------------------------------------------------------------- #

def _in_silence() -> bool:
    hours = _cfg("chat.silence_hours") or []
    if not hours:
        return False
    try:
        start, end = int(hours[0]), int(hours[1])
    except (TypeError, ValueError, IndexError):
        return False
    now = time.localtime().tm_hour
    return start <= now < end if start <= end else (now >= start or now < end)


def _strip_prefix(text: str) -> str:
    for prefix in _bot.config.prefixes:
        if prefix and text.startswith(prefix):
            return text[len(prefix):].strip()
    return text.strip()


def _should_reply(ctx: Context) -> bool:
    trigger = _cfg("chat.trigger", {}) or {}
    text = ctx.pure_text.strip()

    # 指令交给其它插件，别抢
    raw = ctx.pure_text.strip()
    if any(raw.startswith(p) and p for p in _bot.config.prefixes):
        return False

    # 私聊默认每条都回
    if not ctx.is_group:
        return True

    if trigger.get("at", True) and _bot.id and str(_bot.id) in ctx.event.ats:
        return True

    for prefix in trigger.get("prefix") or []:
        if prefix and text.startswith(str(prefix)):
            return True

    for word in trigger.get("keywords") or []:
        if word and str(word) in text:
            return True

    probability = float(trigger.get("probability", 0) or 0)
    if probability > 0 and random.random() < probability:
        return True

    return False


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

async def _remember_later(ctx: Context, dialogue: str) -> None:
    """后台抽取长期事实，不阻塞回复。"""
    if not _cfg("memory.facts.auto_extract", True):
        return
    _fact_counter[ctx.user_id] += 1
    if _fact_counter[ctx.user_id] % _FACT_EVERY != 0:
        return
    try:
        await _curator.extract_facts(ctx.user_id, ctx.nickname, ctx.scope, dialogue)
    except Exception as exc:
        log.debug("事实抽取跳过：%s", exc)


async def _send_split(ctx: Context, text: str) -> None:
    reply_cfg = _cfg("chat.reply", {}) or {}
    max_len = int(reply_cfg.get("max_len", 120))
    delay_range = reply_cfg.get("delay") or [0.6, 1.6]

    if not reply_cfg.get("split", True) or len(text) <= max_len:
        await ctx.send(text, quote=bool(reply_cfg.get("quote", False)))
        return

    chunks = _split_text(text, max_len)
    for index, chunk in enumerate(chunks):
        if index:
            low, high = (list(delay_range) + [1.0, 1.0])[:2]
            await asyncio.sleep(random.uniform(float(low), float(high)))
        await ctx.send(chunk)


def _split_text(text: str, max_len: int) -> list[str]:
    """按句子边界切分长回复。"""
    chunks: list[str] = []
    rest = text
    while len(rest) > max_len:
        window = rest[:max_len]
        cut = max(window.rfind("\n"), window.rfind("。"), window.rfind("！"),
                  window.rfind("？"), window.rfind("，"))
        cut = cut + 1 if cut > max_len * 0.4 else max_len
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        chunks.append(rest.strip())
    return [c for c in chunks if c]


def _multimodal_content(ctx: Context, text: str) -> Any:
    """有图就拼成多模态内容，否则纯文本。"""
    images = ctx.chain.image_urls
    if not images:
        return text
    content: list[dict[str, Any]] = [{"type": "text", "text": text or "（发了一张图）"}]
    for url in images[:3]:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return content


@plugin.on(MessageEvent, priority=-1)
async def chat(ctx: Context):
    if not _cfg("chat.enable", True):
        return False
    if ctx.is_group and not _cfg("chat.group", True):
        _observe(ctx)
        return False
    if not ctx.is_group and not _cfg("chat.private", True):
        return False
    if _in_silence():
        return False

    if not _should_reply(ctx):
        _observe(ctx)
        return False

    if not _bot.llm.available:
        await ctx.send("还没配置大模型的 api_key，先在 config/roselia.yaml 里填上吧")
        return True

    text = _strip_prefix(ctx.pure_text)
    if not text and not ctx.chain.image_urls:
        text = "（只 @ 了你一下，没说话）"

    # 记录用户这一句
    _session.add_user(ctx.scope, ctx.user_id, ctx.nickname, text)
    _buffers[ctx.scope].append(("user", f"{ctx.nickname}：{text}"))

    content = _multimodal_content(ctx, text)
    messages = _build_messages(ctx, content, text)

    declarations = None
    if _cfg("chat.tools.enable", True):
        declarations = _bot.tools.declarations(
            limit=int(_cfg("chat.tools.max", 24)), ctx=ctx)

    try:
        result = await _agent.run(messages, ctx=ctx, tool_declarations=declarations)
        answer = result.text.strip()
    except Exception as exc:
        log.exception("对话生成失败")
        await ctx.send("脑子卡了一下，等下再说")
        return True

    if not answer:
        return True

    # 落库 + 更新上下文
    _session.add_assistant(ctx.scope, answer)
    _buffers[ctx.scope].append(("assistant", answer))

    await _send_split(ctx, answer)

    dialogue = "\n".join(
        f"{'对方' if role == 'user' else '我'}：{content}"
        for role, content in list(_buffers[ctx.scope])[-10:]
    )
    asyncio.create_task(_remember_later(ctx, dialogue))
    return True


# --------------------------------------------------------------------------- #
# 记忆管理指令
# --------------------------------------------------------------------------- #

@plugin.command("重置对话", "清除对话", "/clear", "忘掉对话")
async def reset_chat(ctx: Context):
    count = _session.reset(ctx.scope)
    _buffers[ctx.scope].clear()
    await ctx.send(f"好，刚才聊的 {count} 条都忘了")
    return True


@plugin.command("我的记忆", "查看记忆")
async def show_facts(ctx: Context):
    target = ctx.user_id
    facts = _bot.memory.facts(target)
    impression = _bot.memory.impression(target, "user")
    if not facts and not impression:
        await ctx.send("还没记住你什么呢")
        return True

    lines = []
    if facts:
        lines.append("我记得：\n" + "\n".join(f"· {f}" for f in facts))
    if impression:
        lines.append(f"对你的印象：{impression}")
    await ctx.send("\n\n".join(lines))
    return True


@plugin.command("忘记我", "清除记忆")
async def forget_me(ctx: Context):
    removed = _bot.memory.clear_facts(ctx.user_id)
    _bot.memory.clear_impression(ctx.user_id, "user")
    await ctx.send(f"忘了 {removed} 条关于你的事")
    return True


# --------------------------------------------------------------------------- #
# 给模型用的记忆工具
# --------------------------------------------------------------------------- #

@plugin.tool("remember", "记住关于当前对话用户的一条长期事实，例如他的喜好、身份、习惯")
async def tool_remember(ctx: Context, fact: str) -> str:
    """fact: 要记住的事实，一句话，第三人称"""
    if ctx is None:
        return "没有上下文，无法记录"
    _bot.memory.add_fact(ctx.user_id, fact, scope=ctx.scope)
    return f"记住了：{fact}"


@plugin.tool("recall", "检索过去聊过的内容或已记住的事实")
async def tool_recall(ctx: Context, query: str) -> str:
    """query: 要回忆的关键词或问题"""
    if ctx is None:
        return "没有上下文"
    facts = _bot.memory.search_facts(query, user_id=ctx.user_id)
    hits = _bot.memory.search(query, top_k=3)
    lines = []
    if facts:
        lines.append("事实：" + "；".join(facts[:5]))
    if hits:
        lines.append("旧对话：" + "；".join(h["content"][:80] for h in hits))
    return "\n".join(lines) if lines else "没找到相关记忆"


@plugin.tool("current_time", "获取当前日期和时间")
async def tool_time() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %A", time.localtime())


# --------------------------------------------------------------------------- #
# 生命周期
# --------------------------------------------------------------------------- #

@plugin.on_startup
async def _setup():
    global _bot, _session, _curator, _agent
    _bot = plugin.bot
    _session = SessionStore(_bot.memory, _bot.config)
    _curator = Curator(_bot.memory, _bot.config, _bot.llm)
    _agent = Agent(_bot.llm, _bot.tools, _bot.config)
    log.info("AI 对话已就绪（模型=%s，工具=%d）", _bot.llm.model, len(_bot.tools))


@plugin.on(GroupMessageEvent, priority=-5)
async def _cache_group_name(ctx: Context):
    """顺手把群名缓存下来，写提示词时更有场景感。"""
    if ctx.group_id in _group_names:
        return False
    info = await _bot.call_api("get_group_info", group_id=ctx.group_id)
    if info and info.get("group_name"):
        _group_names[ctx.group_id] = str(info["group_name"])
    return False
