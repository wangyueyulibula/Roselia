"""示例插件：复读机 + 一个给模型用的计算器。

把本文件复制到 ``plugins/`` 下改个名字就是一个新插件。
插件被加载时会自动发现模块里的 ``plugin`` 变量。
"""

from __future__ import annotations

from roselia import Context, Plugin

# 名字要唯一；description 会出现在「帮助」里
plugin = Plugin("echo", "示例：复读与计算", version="1.0")


@plugin.command("复读", "echo")
async def echo(ctx: Context):
    """复读 [内容] —— 把你说的话重复一遍"""
    text = ctx.args.strip()
    if not text:
        await ctx.send("复读什么？")
        return True
    await ctx.send(text)
    return True


@plugin.tool("calc", "计算一个四则运算表达式，例如 (3+5)*2")
async def calc(expression: str) -> str:
    """expression: 只包含数字和 + - * / ( ) 的表达式"""
    allowed = set("0123456789+-*/(). ")
    if not set(expression) <= allowed:
        return "表达式里只能有数字和 + - * / ( )"
    try:
        # 限制 eval 的可用名字，避免执行任意代码
        value = eval(expression, {"__builtins__": {}}, {})  # noqa: S307
    except Exception as exc:
        return f"算不出来：{exc}"
    return f"{expression} = {value}"
