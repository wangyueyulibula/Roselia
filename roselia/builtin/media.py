"""多模态输出：文生图、语音合成。

都走 OpenAI 兼容接口（``/images/generations``、``/audio/speech``），
所以换成任何兼容网关都能用。本地跑模型要额外维护两套服务（出图一套、
语音一套，各自的权重和依赖）；这里只保留「一条 HTTP 调用」的路径，
需要本地部署时挂个兼容网关即可。
"""

from __future__ import annotations

import base64
import os
import time

from roselia import Context, Image, Plugin, Record
from roselia.log import get_logger
from roselia.utils.http import http

log = get_logger("media")

plugin = Plugin("media", "文生图 / 语音合成", version="1.0")


def _llm_base() -> str:
    return str(plugin.bot.config.get("llm.base_url", "https://api.openai.com/v1")).rstrip("/")


def _headers() -> dict[str, str]:
    key = str(plugin.bot.config.get("llm.api_key", "") or "")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


# --------------------------------------------------------------------------- #
# 文生图
# --------------------------------------------------------------------------- #

@plugin.command("画", "画画", "生成图片")
async def draw(ctx: Context):
    """画 [描述]"""
    if not plugin.bot.config.get("features.image.enable", False):
        await ctx.send("文生图没开。在 config/roselia.yaml 里把 features.image.enable 改成 true 再用")
        return True

    prompt = (ctx.args or "").strip()
    if not prompt:
        await ctx.send("画什么？比如：画 一只戴墨镜的柴犬")
        return True

    await ctx.send("画着呢，等一会儿")
    try:
        path = await generate_image(prompt)
    except Exception as exc:
        log.warning("文生图失败：%s", exc)
        await ctx.send(f"没画出来：{exc}")
        return True

    await ctx.send(Image(file=path))
    return True


async def generate_image(prompt: str) -> str:
    model = str(plugin.bot.config.get("features.image.model", "gpt-image-1"))
    size = str(plugin.bot.config.get("features.image.size", "1024x1024"))
    payload = {"model": model, "prompt": prompt, "n": 1, "size": size}

    data = await http.post_json(f"{_llm_base()}/images/generations", payload, headers=_headers())
    if not data:
        raise RuntimeError("接口没有返回内容")
    if data.get("error"):
        raise RuntimeError(str((data["error"] or {}).get("message", "未知错误")))

    items = data.get("data") or []
    if not items:
        raise RuntimeError("没有生成结果")

    os.makedirs("data/cache", exist_ok=True)
    path = os.path.join("data/cache", f"draw_{int(time.time())}.png")

    if items[0].get("b64_json"):
        with open(path, "wb") as fp:
            fp.write(base64.b64decode(items[0]["b64_json"]))
    elif items[0].get("url"):
        path = await _download(items[0]["url"], path)
    else:
        raise RuntimeError("返回里既没有 url 也没有 b64_json")
    return path


async def _download(url: str, path: str) -> str:
    content = await http.get_bytes(url)
    with open(path, "wb") as fp:
        fp.write(content)
    return path


@plugin.tool("generate_image", "根据描述生成一张图片并发送到当前对话")
async def tool_image(ctx: Context, prompt: str) -> str:
    """prompt: 画面描述，越具体越好"""
    if not plugin.bot.config.get("features.image.enable", False):
        return "文生图功能未开启"
    if ctx is None:
        return "没有对话上下文"
    path = await generate_image(prompt)
    await ctx.send(Image(file=path))
    return f"已生成并发送图片：{prompt}"


# --------------------------------------------------------------------------- #
# 语音合成
# --------------------------------------------------------------------------- #

@plugin.command("语音", "朗读")
async def tts(ctx: Context):
    """语音 [要读的内容]"""
    if not plugin.bot.config.get("features.tts.enable", False):
        await ctx.send("语音没开。把 config/roselia.yaml 里 features.tts.enable 改成 true")
        return True

    text = (ctx.args or "").strip()
    if not text:
        await ctx.send("要读什么？")
        return True

    try:
        path = await synthesize(text)
    except Exception as exc:
        log.warning("语音合成失败：%s", exc)
        await ctx.send(f"合成失败：{exc}")
        return True

    await ctx.send(Record(file=path))
    return True


async def synthesize(text: str) -> str:
    model = str(plugin.bot.config.get("features.tts.model", "tts-1"))
    voice = str(plugin.bot.config.get("features.tts.voice", "alloy"))
    payload = {"model": model, "input": text[:1000], "voice": voice, "response_format": "mp3"}

    response = await http.post(f"{_llm_base()}/audio/speech", json=payload, headers=_headers())
    try:
        if response.status >= 400:
            detail = await response.text()
            raise RuntimeError(f"HTTP {response.status}: {detail[:120]}")
        audio = await response.read()
    finally:
        response.release()

    os.makedirs("data/cache", exist_ok=True)
    path = os.path.join("data/cache", f"tts_{int(time.time())}.mp3")
    with open(path, "wb") as fp:
        fp.write(audio)
    return path


@plugin.tool("speak", "把一段文字转成语音发到当前对话")
async def tool_tts(ctx: Context, text: str) -> str:
    """text: 要朗读的文字"""
    if not plugin.bot.config.get("features.tts.enable", False):
        return "语音功能未开启"
    if ctx is None:
        return "没有对话上下文"
    path = await synthesize(text)
    await ctx.send(Record(file=path))
    return "已发送语音"
