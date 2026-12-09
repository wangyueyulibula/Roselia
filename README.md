<div align="center">

<img src="assets/avatar.png" alt="Roselia" width="220">

# Roselia

**一个 8,800 行的 QQ 机器人框架：多协议接入 + LLM 工具调用 + 长期记忆**

兼容 OneBot v11 / Milky · 只要两个依赖 · 单文件 SQLite

[![CI](https://github.com/wangyueyulibula/Roselia/actions/workflows/ci.yml/badge.svg)](https://github.com/wangyueyulibula/Roselia/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-2-brightgreen)
![Tests](https://img.shields.io/badge/tests-55%20passed-brightgreen)
![License](https://img.shields.io/badge/license-CC%20BY--NC--SA%204.0-lightgrey)

[快速开始](#快速开始) · [工作原理](docs/how-it-works.md) · [插件开发](docs/plugin-guide.md) · [设计取舍](docs/architecture.md)

</div>

---

## 这是什么

Roselia 是一个能跑在 QQ 群里的机器人框架。它做的事情很朴素：

- 从协议端收消息，交给插件处理，把结果发回去
- 需要「动脑子」的时候，把对话交给大模型，模型可以反过来调用你的函数
- 记得住人，不是每次都从零开始聊

设计目标只有一个：**在够用的前提下，把每个部件压到最小**。
没有微服务、没有消息队列、没有向量数据库，一个进程、一个 SQLite 文件跑完全部。

```
55 个 Python 文件 · 8,813 行
2 个必需依赖（aiohttp + PyYAML）
1 个 SQLite 文件，零外部服务
15 个工具声明，全部从类型注解生成
冷启动 87 ms，空载 52 MB
```

---

## 特性

| | |
|---|---|
| **多协议** | OneBot v11 正向 WS / 反向 WS / HTTP webhook，Milky 1.3。一套 `Protocol` 抽象，换协议不动业务代码 |
| **工具调用** | 插件函数加个装饰器就能被模型调用，JSON Schema 从类型注解推导，不用手写 |
| **长期记忆** | 短期上下文 + 对话记录 + 事实/印象三层。SQLite FTS5 检索，中文免分词 |
| **极轻** | 2 个依赖（aiohttp + PyYAML），冷启动 87ms，空载 52MB |
| **可预测** | 事件按优先级串行分发，返回真值即中断。「指令 > 词库 > 闲聊」是天然的 |
| **可调试** | `--check` 自检不连协议端；WebUI 有状态/插件/记忆/任务/工具/日志六个页面 |

---

## 快速开始

### 1. 装依赖

```bash
pip install -r requirements.txt
```

### 2. 自检（不连协议端，安全）

```bash
python main.py --check
```

会打印一份报告：协议端是否可达、模型 key 有没有填、每个插件加载了多少
handler / tool、记忆库在哪，并指出问题：

```
  协议端      ws://127.0.0.1:3001  可达
              ⚠ 该地址已有服务在监听。如果上面已经跑着另一个机器人，
                两个程序会同时收到消息并各自回复。启动前请先关掉另一个。
  模型        openai / gpt-4o-mini  ⚠ key 未配置，AI 对话不可用
  插件        9 个已加载，0 个失败
```

**自检不会连接任何协议端**，所以可以和现有机器人共存。

### 3. 填两项配置

打开 `config/roselia.yaml`（首次启动自动生成，带注释）：

```yaml
bot:
  master: [你的QQ号]              # 必填，否则管理指令不可用

llm:
  api_key: sk-xxx                # 必填，否则 AI 对话不可用
  base_url: https://api.openai.com/v1   # DeepSeek / Moonshot / Ollama 改这里
  model: gpt-4o-mini
```

### 4. 启动

```bash
python main.py
```

Windows 双击 `启动.bat`，Linux/macOS 用 `./start.sh`。

### 5. 接上协议端

| 你的协议端 | 怎么配 |
|---|---|
| NapCat / LLOneBot / Lagrange | 保持 `mode: ws_client`，填它们的正向 WS 地址（默认 `ws://127.0.0.1:3001`） |
| 只能反向连的部署 | 改 `mode: ws_server`，协议端填 `ws://<本机IP>:8080/onebot/v11/ws` |
| 走 HTTP | `mode: http`，`api_base` 填协议端地址 |
| Milky (Yogurt) | `protocol.type: milky` |

浏览器打开 `http://127.0.0.1:5008` 就是控制台。

> ⚠️ 别和另一个机器人共用同一个协议端，否则同一条消息会被回复两次。

### 命令行

```bash
python main.py --check                # 自检，不连接协议端
python main.py -c config/other.yaml   # 指定配置（多开时用）
python main.py --no-webui             # 纯机器人模式
python main.py --log-level DEBUG
python -m roselia                        # 也可以这么跑
```

---

## 工作原理

一条「@Roselia 杭州今天热吗」的完整旅程：

```
协议端 ──WS──► protocol/onebot11.py ──Event──► event/bus.py
                                                    │ 按优先级串行匹配
                                                    ▼
                                            builtin/chat.py
                                       判断该不该回 → 拼提示词
                                                    │
                                                    ▼
                                            llm/agent.py
                                    ┌───────────────┴───────────────┐
                                    │ 模型要调 get_weather(杭州)     │
                                    ▼                               │
                            llm/registry.py 执行工具                 │
                                    │ 结果回灌                      │
                                    └───────────────┬───────────────┘
                                                    ▼
                                            模型生成回复
                                                    │
                                           拆句 + 打字延迟
                                                    ▼
                                              send_group_msg
```

想看细节（消息模型、总线为什么串行、Schema 怎么推导、记忆三层、cron 怎么算、
并发模型、错误处理分层）→ **[docs/how-it-works.md](docs/how-it-works.md)**

---

## 写一个插件

放到 `plugins/` 下就行，不需要注册，不需要改框架代码。

```python
# plugins/hello.py
from roselia import Context, Plugin

plugin = Plugin("hello", "打个招呼", version="1.0")


@plugin.command("你好", "hi")
async def hello(ctx: Context):
    """跟我打个招呼"""
    await ctx.reply(f"你好，{ctx.nickname}")


@plugin.tool("get_time", "获取当前时间")
async def get_time() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S")
```

加完重启，或在 WebUI 插件页点「重载」。

### 更多

```python
@plugin.command("天气", "查天气")        # 天气 / 天气 北京 / /天气北京
async def weather(ctx):
    await ctx.send(f"查 {ctx.args}")

@plugin.keyword("早安", "晚安")          # 包含关键词即触发
async def greet(ctx): ...

@plugin.regex(r"^(\d{6})$")             # 正则，结果在 ctx.match
async def code(ctx): ...

@plugin.on(GroupMessageEvent, priority=5)   # 最底层：直接挂事件
async def watch(ctx):
    if "广告" in ctx.pure_text:
        await ctx.recall()
        await ctx.mute(600)
        return True                     # 中断，后面的 handler 不再执行

@plugin.schedule(cron="0 9 * * *")      # 每天 9 点
async def morning():
    await plugin.bot.send_group(123456, "早上好")
```

工具的参数描述写在 docstring 里，或者用 `Annotated`：

```python
@plugin.tool()
async def search(ctx: Context, keyword: str, limit: int = 5) -> str:
    """搜索资料
    keyword: 搜索词
    limit: 返回条数"""
```

完整 API（Context / 消息段 / 记忆 / 调度 / 生命周期）→
**[docs/plugin-guide.md](docs/plugin-guide.md)**

---

## 内置功能

8 个插件，15 个可被模型调用的工具。

| 插件 | 能做什么 |
|---|---|
| `chat` | AI 对话：@ / 前缀 / 关键词 / 概率触发，上下文、事实、印象、检索，工具调用，长回复拆句 |
| `basic` | 帮助菜单、天气、塔罗、运势、点歌、随机图、ping |
| `admin` | 禁言 / 解禁 / 踢人 / 撤回 / 改名片、欢迎语、关键词词库、反刷屏、黑名单 |
| `fun` | 骰子、猜拳、抽签、猜数字、复读 |
| `media` | 文生图、语音合成（OpenAI 兼容接口） |
| `feed` | RSS / Atom 订阅推送（B站/微博/知乎可经 RSSHub 转 RSS） |
| `schedule` | 定时提醒：`提醒 明天8点 开会`、`每天9点`、`每周一7点` |
| `system` | 状态、插件列表、重载、版本、重启 |

---

## WebUI

`http://127.0.0.1:5008`，一个 HTML 文件，没有构建步骤。

| 页面 | 能做什么 |
|---|---|
| 概览 | 运行时长、消息量、插件数、token 用量、记忆占用 |
| 插件 | 查看 / 重载 / 启停，加载失败标红 |
| 记忆 | 按会话浏览消息、清空、看统计 |
| 任务 | 定时任务列表、下次执行时间、删除 |
| 工具 | 所有可被模型调用的函数及其 schema |
| 配置 | 常用项可视化修改（保存即热重载） |
| 对话 | 调试对话框，直接打模型，不经过 QQ |
| 日志 | WebSocket 实时推送 |

默认只监听 `127.0.0.1`。要对外暴露就设 `webui.token`，
所有请求需要带 `?token=xxx` 或 `X-Token` 头。

---

## 配置

`config/roselia.yaml`，改完保存，2 秒内自动热重载（不用重启）。
完整字段见 [config/roselia.example.yaml](config/roselia.example.yaml)。

```yaml
bot:
  name: Roselia                # 会注入 AI 人格提示词
  master: [123456]          # 主人 QQ，可多个
  prefix: ["/"]             # 指令前缀

llm:
  provider: openai          # openai（任何兼容接口）| gemini
  base_url: https://api.openai.com/v1
  api_key: sk-xxx
  model: gpt-4o-mini
  persona: |
    你是{bot_name}，一个待在群里的普通网友。说话口语化、简短。

chat:
  trigger:
    at: true                # 被 @ 时回复
    probability: 0.05       # 5% 概率主动插话
    keywords: ["小v"]        # 提到就回
  context:
    window: 24              # 上下文条数
  reply:
    split: true             # 长回复拆多条
    max_len: 120

memory:
  facts:
    auto_extract: true      # 自动从对话里抽长期事实
  rag:
    top_k: 4                # 检索几条旧对话
```

---

## 测试

```bash
python -m unittest discover -s tests -t .   # 55 个用例
python tests/smoke_webui.py                 # WebUI 接口冒烟
```

```
Ran 55 tests in 1.4s
OK
```

覆盖：消息链解析与 CQ 码转义、事件工厂、总线优先级与异常隔离、插件指令匹配、
Schema 推导、配置合并、cron 计算、记忆读写与检索、LLM 工具调用闭环
（本地 mock 服务，不联网）、插件端到端链路、WebUI 全部接口。

---

## 目录结构

```
roselia/
├── core/            Bot（中枢）· Context（一次事件的所有句柄）
├── event/           事件模型 · 总线（优先级串行）
├── message/         消息段 · 消息链 · CQ 码解析
├── protocol/        onebot11.py（三种传输）· milky.py
├── llm/             provider 抽象 · openai · gemini · 工具注册表 · agent 循环
├── memory/          SQLite 存储 · 会话上下文 · 记忆蒸馏
├── plugin/          Plugin 装饰器 API · 加载器（热重载）
├── webui/           aiohttp 后端 · 单文件前端
├── builtin/         chat · basic · admin · fun · media · feed · schedule · system
├── scheduler.py     cron + 一次性提醒
├── config.py        类型化配置 + 热重载
├── log.py           彩色控制台 + 轮转文件
└── utils/           HTTP 客户端

plugins/             你自己的插件（示例：echo.py）
config/roselia.yaml     配置（首次启动生成）
data/                数据库 / 日志 / 缓存
docs/                原理 · 插件指南 · 架构取舍
tests/               55 个用例
```

---

## 设计取舍

六个决定了整体形态的选择：

1. **插件声明用装饰器，schema 从类型注解推导。**
   声明和实现贴在一起，不可能走散。

2. **事件按优先级串行，返回真值即中断。**
   「指令 > 词库 > 闲聊」是天然的，不需要每个插件自己判断该不该管。

3. **记忆用单个 SQLite + FTS5，不用 Redis、不用向量库。**
   群里闲聊只进内存，只有机器人参与过的对话才落库 —— 否则热闹的群一天就灌满。

4. **协议层一个 `Protocol` 抽象，OneBot 三种传输合一个类。**
   换协议不动业务代码，也不用维护三份几乎相同的接收循环。

5. **配置一个文件 + 默认值兜底 + mtime 轮询热重载。**
   不用 watchdog，缺字段不会 `KeyError`。

6. **WebUI 是单文件 HTML，没有构建步骤。**
   改文本就是改功能，不用装 node_modules。

每一条的代价都写在 [docs/architecture.md](docs/architecture.md) 里。

---

## 已知限制

- **Milky 只覆盖基础消息**：文本 / 图片 / 语音 / 视频 / @ / 回复 / 表情。
  合并转发、表情回应、文件上传没做。
- **没有多端接入**：只有 QQ 一个入口，Telegram / Android / 网页端都没做。
- **没有插件沙箱**：插件就是 Python 代码，跑在同一进程里，只装信任的插件。
- **没有消息队列**：某个 handler 卡 20 秒，这段时间的事件会堆在接收缓冲区。
- **语义检索弱**：FTS5 是字面匹配，不懂同义词。
- **RSS 轮询是串行的**：订阅超过 50 个会明显变慢。

---

## License

[CC BY-NC-SA 4.0](LICENSE)：可自由使用、修改、以相同协议再分发，**禁止商业用途**。
