# 工作原理

这篇讲 Roselia 内部是怎么跑起来的：一条消息从协议端进来，到回复发出去，
中间经过了什么。适合想改框架、写插件、或者评估它是否够用的人读。

> 只想快速跑起来 → [README](../README.md)
> 想看设计取舍和代价 → [architecture.md](architecture.md)
> 想写插件 → [plugin-guide.md](plugin-guide.md)

---

## 目录

- [1. 一次消息的完整旅程](#1-一次消息的完整旅程)
- [2. 消息模型：为什么是裸 dict](#2-消息模型为什么是裸-dict)
- [3. 事件总线：优先级串行](#3-事件总线优先级串行)
- [4. 插件加载：从文件到 handler](#4-插件加载从文件到-handler)
- [5. Function Calling 闭环](#5-function-calling-闭环)
- [6. 记忆的三层结构](#6-记忆的三层结构)
- [7. 上下文是怎么拼出来的](#7-上下文是怎么拼出来的)
- [8. 定时任务：cron 怎么算](#8-定时任务cron-怎么算)
- [9. 并发模型](#9-并发模型)
- [10. 错误处理分层](#10-错误处理分层)

---

## 1. 一次消息的完整旅程

假设群里有人发了一句「@Roselia 杭州今天热吗」。

```
 ┌─────────────┐
 │  协议端      │  NapCat / LLOneBot / Lagrange / Yogurt
 │ (OneBot v11)│
 └──────┬──────┘
        │  {"post_type":"message","message_type":"group", ...}
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ protocol/onebot11.py::_dispatch_payload                  │
 │   ① json.loads                                           │
 │   ② 有 echo + status ? → 是 API 响应，唤醒等待的 Future   │
 │   ③ 否则 build_event() → GroupMessageEvent               │
 │   ④ 丢弃自己发的消息                                      │
 │   ⑤ await self._emit(event)                              │
 └──────┬───────────────────────────────────────────────────┘
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ core/bot.py::_on_event                                   │
 │   ctx = Context(self, event)                             │
 │   await self.bus.dispatch(ctx)                           │
 └──────┬───────────────────────────────────────────────────┘
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ event/bus.py::dispatch                                   │
 │   ① 过中间件（黑名单等），False 则丢弃                     │
 │   ② 按 priority 降序遍历 handler                          │
 │   ③ handler.match(ctx)：isinstance + rule                │
 │   ④ await asyncio.wait_for(cb(ctx), timeout=20)          │
 │   ⑤ 返回真值 → 中断，后面的 handler 不再执行               │
 └──────┬───────────────────────────────────────────────────┘
        │ 命中 builtin/chat.py::chat（priority=-1，兜底）
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ chat.py                                                  │
 │   ① _should_reply()：@ / 前缀 / 关键词 / 概率             │
 │   ② _buffers[scope] 追加这条消息（内存 deque）            │
 │   ③ memory.add_message() 落库（只存参与过的对话）          │
 │   ④ _system_prompt()：人格 + 时间 + 事实 + 印象 + 检索     │
 │   ⑤ Agent.run(messages, tools)                           │
 └──────┬───────────────────────────────────────────────────┘
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ llm/agent.py::run                                        │
 │   completion = provider.chat(messages, tools)            │
 │   ├─ 无 tool_calls → 返回文本                             │
 │   └─ 有 tool_calls → 执行工具 → 结果回灌 → 再来一轮        │
 └──────┬───────────────────────────────────────────────────┘
        │ 模型可能先调 get_weather(city="杭州")
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ llm/registry.py::invoke                                  │
 │   ① 参数清洗（只留签名里有的）                             │
 │   ② 注入 ctx / bot / config                              │
 │   ③ 调插件函数，结果 str 或 json.dumps                     │
 └──────┬───────────────────────────────────────────────────┘
        ▼
 ┌──────────────────────────────────────────────────────────┐
 │ Context.send() → Bot.send_to_event()                     │
 │   → protocol.call("send_group_msg", group_id, message)   │
 │   → ws.send_json({"action":..., "echo":...})             │
 │   → await Future（等协议端回同一 echo）                    │
 └──────────────────────────────────────────────────────────┘
```

同时，`chat.py` 在返回前 `asyncio.create_task(_remember_later(...))`，
后台异步把这段对话蒸馏成长期事实，不阻塞回复。

---

## 2. 消息模型：为什么是裸 dict

OneBot 的线上格式就是：

```json
{"type": "image", "data": {"file": "a.jpg", "url": "https://..."}}
```

Roselia 的消息段就是这个结构的薄包装：

```python
class Segment:
    type = "text"
    def __init__(self, **data):
        self.data = {k: v for k, v in data.items() if v is not None}
    def to_dict(self):
        return {"type": self.type, "data": self.data}
```

没有校验、没有序列化器、没有嵌套递归。`MessageChain.to_onebot()`
就是把每个段 `to_dict()` 拼成列表，可以直接丢给协议端。

**为什么不做校验？** 因为各家协议端的字段差异极大：NapCat 的 `at` 里
`qq` 是字符串，LLOneBot 可能是整数；图片有时给 `file`，有时给 `url`，
有时两个都给。强校验的结果是「少一个字段就整条消息丢掉」。
所以事件工厂统一用 `.get()` + 默认值：

```python
group_id=_to_int(data.get("group_id"))
sender=_parse_sender(data.get("sender") or {})
```

**代价**：拼错的字段名不会报错，只会静默变成 `None`。
用 `Segment.__getattr__` 兜了一层，访问不存在的字段会抛 `AttributeError`。

### CQ 码

有些实现只发 CQ 码字符串而不是段数组，所以 `parse_cq()` 做了双向转换，
包括转义规则（`&#91;` `&#93;` `&#44;` `&amp;`）。测试里有一条
`test_escape_roundtrip` 专门保证 `to_cq() → parse_cq()` 是无损的。

---

## 3. 事件总线：优先级串行

### 为什么不用并行

常见写法是「每个事件起一个 task，每个 handler 再起一个 task」。
结果是一条消息触发所有插件，谁也拦不住谁：用户发「/禁言 @某人」，
群管插件禁言了，AI 插件还要再回一句「好呀」，娱乐插件再回个表情。

### 串行 + 中断

```python
async def dispatch(self, ctx):
    for mw in self._middlewares:            # 中间件先过滤
        if await mw(ctx.event) is False:
            return

    for handler in self._handlers:          # 已按 priority 降序
        if not await handler.match(ctx):
            continue
        result = await asyncio.wait_for(handler.callback(ctx), handler.timeout)
        if result:                          # 真值 = 已处理
            return
```

优先级是插件级的，也可以单个 handler 覆盖：

| 优先级 | 谁 | 做什么 |
|---:|---|---|
| 10 | `admin` | 禁言/踢人这类管理指令，命中就结束 |
| 5 | `admin` 的欢迎语 | 入群事件 |
| 0 | `basic` `fun` `media` `schedule` `system` | 普通指令 |
| -1 | `chat` | 兜底闲聊 |
| -2 | `admin` 词库 | 关键词自动回复 |
| -3 | `admin` 反刷屏 | 只观察，永远返回 False |
| -5 | `chat` 群名缓存 | 只观察 |

所以「指令 > 词库 > 闲聊」是天然的，不需要每个插件自己判断
「这条消息是不是别人该处理的」。

### 代价与兜底

串行意味着慢 handler 会挡住后面的人。两个机制：

1. `timeout`（默认 20 秒），超时记一笔然后跳过
2. 超过 1 秒打一条 `慢 handler` 日志

耗时的活（下载、模型调用）在业务层自己 `create_task`，
`chat.py` 就是这么做的 —— 判断完该回，立刻把生成丢到后台。

---

## 4. 插件加载：从文件到 handler

```
plugins.dirs = ["plugins", "roselia/builtin"]
        │
        ▼
 遍历目录，收集 .py 和带 __init__.py 的包
        │
        ▼
 模块名 = 相对项目根的路径         plugins/echo.py → "plugins.echo"
        │                        roselia/builtin/chat.py → "roselia.builtin.chat"
        ▼
 importlib.import_module() → importlib.reload()   # 保证读到磁盘最新
        │
        ▼
 plugin_of(module)   # 找 PLUGIN / plugin / plugins / setup()
        │
        ▼
 plugin.register(bot)
   ├─ handler  → bot.bus.add()
   ├─ tool     → bot.tools.add()
   ├─ schedule → bot.scheduler.add()
   └─ on_startup 钩子
```

几个设计点：

**失败隔离**。一个插件导入失败不会影响其它插件：

```python
try:
    module = importlib.import_module(module_name)
except Exception as exc:
    self._errors[module_name] = f"{type(exc).__name__}: {exc}"
    return []
```

错误信息会出现在 `--check` 报告和 WebUI 插件页里，不用翻日志。

**热重载 = 卸载 + reload + 重注册**。

```python
await self.unload(name)        # 摘掉 handler / tool / schedule
importlib.reload(module)       # 重新执行模块代码
await plugin.register(bot)     # 重新挂上
```

注意 `importlib.reload` 不会重置模块级全局变量（比如 `chat._buffers`），
需要清理的写在 `on_shutdown` 里。

**没有分批加载**。`batch_size` / `memory_threshold` 这类策略是为「几十个重插件、
单个可能几百 MB」准备的；9 个内置插件全部 import 完只要 87ms，不需要分批。

---

## 5. Function Calling 闭环

这是整个框架里最值得说的一块。

### 从类型注解到 JSON Schema

写插件时只需要：

```python
@plugin.tool()
async def get_weather(ctx: Context, city: str, days: int = 1) -> str:
    """查询指定城市的天气
    city: 城市名，例如 北京
    days: 查未来几天，默认 1"""
```

`llm/schema.py` 做三件事：

1. `inspect.signature()` 拿参数表
2. `typing.get_type_hints(include_extras=True)` 拿带 `Annotated` 的类型
3. 跳过 `INJECTED = {ctx, bot, config, self, cls}`

类型映射：

| 注解 | JSON Schema |
|---|---|
| `str` / `int` / `float` / `bool` | `string` / `integer` / `number` / `boolean` |
| `list[str]` | `{"type":"array","items":{"type":"string"}}` |
| `Literal["a","b"]` | `{"enum":["a","b"]}` |
| `str \| None = None` | `string`，且不进 `required` |
| `Annotated[str, "说明"]` | 带 `description` |

描述优先级：`Annotated` 元数据 > docstring 里的 `参数名: 说明` > 参数名本身。

**这解决的是一类很常见的事故**：`function_declarations` 手写成 JSON，
和函数实现分居两个文件，改名忘了同步就炸。现在声明是推导出来的，
不可能不一致。

### 工具循环

```python
while steps < max_steps:
    completion = await client.chat(messages, tools)

    if not completion.wants_tools:
        return completion.text          # 收工

    messages.append(Message(role="assistant",
                            content=completion.text,
                            tool_calls=completion.tool_calls))

    for call in completion.tool_calls:
        result = await tools.invoke(call.name, call.arguments, ctx)
        messages.append(Message(role="tool", content=result,
                                tool_call_id=call.id, name=call.name))
```

关键点：

- **结果永远是字符串**。`dict`/`list` 走 `json.dumps(ensure_ascii=False)`，
  `None` 变成 `"ok"`。模型只认文本，不需要为每种返回类型写适配。
- **工具失败不中断**。抛异常会被转成 `"错误：工具 xxx 执行失败（...）"`
  回灌给模型，让它自己决定重试还是换个说法。
- **步数用尽有收尾**。达到 `max_steps` 后追加一条系统提示，
  再调一次不带工具的模型，强制它基于已有信息回答。

### 多 provider 的边界

`Provider` 只有两个方法：`chat()` 和 `stream()`。所有「多轮工具调用」
的逻辑都在 `Agent` 里，provider 只负责「发一次请求，解析一次响应」。

OpenAI 用 `tools: [{type:"function", function:{...}}]`，
Gemini 用 `tools: [{functionDeclarations: [...]}]`，工具调用的返回格式也不同
（`tool_calls` vs `functionCall` parts）。这些差异全部关在各自文件里，
`Agent` 看不见。

---

## 6. 记忆的三层结构

```
┌─────────────────────────────────────────────────────────┐
│ 第一层：滚动上下文（内存）                                │
│   _buffers[scope] = deque(maxlen=40)                    │
│   群里每条消息都进，但不落库                              │
│   作用：插话时不会前言不搭后语                            │
└─────────────────────────────────────────────────────────┘
                          │ 只有「机器人参与过」的对话才往下走
                          ▼
┌─────────────────────────────────────────────────────────┐
│ 第二层：对话记录（SQLite messages 表）                    │
│   按 scope 分片：group:123 / private:456                 │
│   作用：重启后还能接上话                                  │
└─────────────────────────────────────────────────────────┘
                          │ 每 6 轮触发一次蒸馏
                          ▼
┌─────────────────────────────────────────────────────────┐
│ 第三层：长期记忆                                          │
│   facts        关于这个人的稳定事实（「养了只猫」）        │
│   impressions  对他的主观印象（「说话很直接」）            │
│   sessions     会话摘要（长对话压缩成三五句）              │
└─────────────────────────────────────────────────────────┘
```

### 为什么不把群消息全存下来

把所有消息都写进 Redis 的话，跑久了内存和磁盘都会被灌满，还得写
定时清理逻辑。这里的做法是：**闲聊只进内存 deque，机器人开口了才落库**。

好处是数据库只记录「真正发生过的对话」，检索质量反而更高
（不会搜到一堆无关的刷屏）。

### 检索为什么用 FTS5 而不是向量

```sql
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content, scope UNINDEXED, tokenize='trigram'
);
```

`trigram` 把文本切成三字符滑窗，对中文天然友好：

```
"我昨天去爬山了，风景很好"
 → "我昨天" "昨天去" "天去爬" "去爬山" "爬山了" ...
```

查 `MATCH '"爬山"'` 能直接命中，**不需要分词、不需要词表、不需要向量库**。

短查询（< 3 字）trigram 用不了，自动退化成 `LIKE '%词%'`：

```python
if self._fts and len(query) >= 3:
    ... MATCH ...
# 兜底
sql = "SELECT * FROM messages WHERE content LIKE ?"
```

**代价**：只能做字面匹配，不懂同义词。问「昨天去哪玩了」搜不到
「爬山」那段。要语义检索就把 `memory.search()` 换掉，接口只有一行。

---

## 7. 上下文是怎么拼出来的

`chat.py::_system_prompt()` 按固定顺序拼：

```
┌─ 人格设定 ──────────── config.llm.persona，{bot_name} 已替换
├─ 说话规则 ──────────── 短句、口语、不用列表、不承认自己是 AI
├─ 【现在】 ──────────── 2026-12-05 16:51 星期五
├─ 【场景】 ──────────── 你在群「xxx」里聊天，当前说话的人是「小明」
├─ 【你记得关于他的事】 ─ facts 表，最多 12 条
├─ 【你对他的印象】 ──── impressions 表
├─ 【你对这个群的印象】 ─ 仅群聊
├─ 【可能相关的旧对话】 ─ FTS5 检索结果，最多 4 条
└─ 【工具】 ──────────── 需要查天气/抽塔罗/定时提醒时直接调用
```

然后是消息列表：

```python
messages = [Message(role="system", content=system)]
messages += [Message(role=r, content=c) for r, c in last_24_of_buffer]
messages.append(Message(role="user", content=user_content))
```

`user_content` 在有图时是 OpenAI 的 vision 格式：

```python
[{"type": "text", "text": "这啥"},
 {"type": "image_url", "image_url": {"url": "https://..."}}]
```

**没有下载图片再转 base64**。走 `download_img()` → Pillow 压缩 → base64
要多一次磁盘 IO 和一次图像解码；这里直接把 URL 丢给模型，代价是依赖
协议端提供的 URL 可公网访问（大部分实现给的是临时 CDN 链接，可用）。

### 回复的分段与节奏

```python
chunks = _split_text(answer, max_len=120)   # 按 。！？， 边界切
for i, chunk in enumerate(chunks):
    if i:
        await asyncio.sleep(random.uniform(0.6, 1.6))
    await ctx.send(chunk)
```

一段长回复拆成几条发，中间有随机延迟，看起来像人在打字。
`chat.reply.split` 可以关掉。

---

## 8. 定时任务：cron 怎么算

不引入 `apscheduler`，自己算：

```python
def next_cron_time(expr, after=None):
    minutes, hours, days, months, weekdays = _compile_cron(expr)
    start = 下一分钟的整点
    for offset in range(0, 366 * 24 * 60):        # 最多往后找一年
        moment = time.localtime(start + offset * 60)
        if (moment.tm_min in minutes and moment.tm_hour in hours
                and moment.tm_mday in days and moment.tm_mon in months
                and cron_weekday in weekdays):
            return start + offset * 60
```

字段解析支持 `*` / `*/n` / `a,b,c` / `a-b`：

```python
_parse_field("*/15", 0, 59)   # {0, 15, 30, 45}
_parse_field("1-3", 0, 59)    # {1, 2, 3}
```

主循环每 5 秒扫一遍：

```python
while running:
    await asyncio.sleep(5)
    for task in tasks:
        if task.next_run <= now:
            task.next_run = task.compute_next(now)
            asyncio.create_task(self._run_task(task))
```

任务分两种：

| 类型 | 存在哪 | 用途 |
|---|---|---|
| 函数任务 | 内存 | 插件用 `@plugin.schedule` 声明，进程重启就没了 |
| 提醒任务 | `tasks` 表 | 用户创建的「每天 9 点提醒我喝水」，跨重启存活 |

一次性提醒用 `payload.once` 标记，执行完自动 `remove()`。

---

## 9. 并发模型

**单事件循环，没有线程。**

```
主协程
 ├─ protocol 接收循环（独立 task，websockets 的 async for）
 ├─ 配置监听（独立 task，每 2 秒查 mtime）
 ├─ 调度循环（独立 task，每 5 秒扫任务）
 ├─ WebUI（aiohttp，同一个 loop）
 └─ bus.dispatch（在接收循环里同步 await）
```

这意味着：

- 任何 handler 里的阻塞调用（`time.sleep`、同步 `requests`、大文件读写）
  会卡住整个机器人
- 所以 `utils/http.py` 全部是 `aiohttp`，`memory` 的 SQLite 操作是
  微秒级的同步调用（可接受），耗时操作一律 `create_task`

**没有消息队列。** 事件从 WS 直接进总线。如果某个 handler 卡 20 秒，
这段时间的事件会堆在 aiohttp 的接收缓冲区里。极端场景需要自己在协议层加队列。

**没有多进程。** 要多开就起多个实例，配不同 `self_id` 和 `webui.port`，
Redis 共享记忆（`memory.redis.enable`）。

---

## 10. 错误处理分层

| 层 | 遇到错误怎么办 |
|---|---|
| 协议层 | 连接断开 → 指数退避重连（2s → 30s）；API 失败 → 抛 `ProtocolError` |
| 总线层 | handler 抛异常 → 记日志 + 计数，继续下一个 handler |
| 工具层 | 工具抛异常 → 转成字符串回给模型，让它自己决定 |
| 业务层 | `bot.call_api()` 吞掉异常返回 `None`（禁言失败、拿不到群列表这类不影响主流程） |

`Bot.call_api()` 是刻意的「宽容」：

```python
async def call_api(self, action, **params):
    try:
        return (await self.protocol.call(action, **params)).get("data")
    except ProtocolError as exc:
        log.warning("API 调用失败：%s", exc)
        return None
```

因为业务代码里 90% 的 API 调用失败都无关紧要。真需要区分时用
`call_api_strict()`，它会把异常抛出来。

---

## 附：一次「@机器人问天气」的耗时分布

实测（本机，DeepSeek）：

| 阶段 | 耗时 |
|---|---:|
| WS 收到 → build_event | < 1 ms |
| 总线匹配 + 触发判断 | < 1 ms |
| 拼 system prompt（含 FTS5 检索） | 3–8 ms |
| 模型第一次返回（决定调工具） | 600–1200 ms |
| 工具执行（wttr.in） | 200–400 ms |
| 模型第二次返回（生成回复） | 500–900 ms |
| 发送 + 拆句延迟 | 0–1600 ms |
| **合计** | **1.5–4 s** |

瓶颈完全在模型和外部 API，框架本身的开销可以忽略。
这也是为什么 Roselia 敢用串行总线：真正慢的地方都在 `create_task` 里。
