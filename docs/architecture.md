# 架构说明

这篇文档解释 Roselia 的几个关键取舍，以及为什么最后长成这样。
如果你只是想写插件，看 [plugin-guide.md](plugin-guide.md) 就够了。

---

## 1. 依赖方向

```
cli → bot → protocol / bus / memory / llm / plugin / scheduler
              ↑
         builtin/*, plugins/*
```

严格单向，没有循环导入：

- `protocol/` 只依赖 `event/` 和 `message/`，不知道 Bot 的存在
- `event/bus.py` 只依赖 `event/model.py`，不知道插件是什么
- `llm/` 只依赖 `config`，不知道 QQ 是什么
- `builtin/*` 依赖所有下层，但不被任何层依赖

**为什么用组合而不是继承。** 协议层很容易长成
`BaseBot → WSBot → ExtendBot → PluginAwareBot` 这样一条链：
每加一层能力就多一层继承，改一处要往上翻四个文件，而且任何一层想换个实现
都得动整条链。

Roselia 的 `Bot` 只持有四个对象：

```python
self.protocol = create_protocol(config, self._on_event)
self.bus      = Bus()
self.memory   = Memory(config)
self.plugins  = PluginManager(self)
```

每个都能单独替换、单独测试。`Bot.start()` 里那几行惰性 import 就是为此存在的
（避免模块级循环依赖）：

```python
async def start(self):
    from roselia.llm import LLMClient, ToolRegistry
    from roselia.memory import Memory
    from roselia.plugin.loader import PluginManager
    from roselia.scheduler import Scheduler
```

---

## 2. 为什么不用 pydantic

用 pydantic 建模消息段的好处是类型安全，代价是：

- `pydantic_core` 是 Rust 扩展，装不上就跑不起来
- 每个字段都要过校验器，事件对象还得写自定义 `__init__` 打补丁
- 序列化走 `TypeAdapter.dump_python(mode="json")`，嵌套一层就是一次递归
- 想区分「只收」和「只发」的字段，得发明 `Annotated[..., OnlySend]` 这类技巧

而 OneBot 的线上格式本来就是一个裸 dict：

```json
{"type": "image", "data": {"file": "a.jpg", "url": "https://..."}}
```

所以 Roselia 的消息段就是这个结构的薄包装：

```python
class Segment:
    type = "text"
    def __init__(self, **data):
        self.data = {k: v for k, v in data.items() if v is not None}
    def to_dict(self):
        return {"type": self.type, "data": self.data}
```

序列化近乎零成本。

**代价是没有任何运行时校验。** 这个取舍是有意的：协议端实现五花八门
（NapCat 的 `at.qq` 是字符串，LLOneBot 可能是整数；图片有时给 `file`，
有时给 `url`），强校验的结果往往是「少一个字段就整条消息丢掉」。
所以事件工厂统一用 `.get()` + 默认值：

```python
group_id=_to_int(data.get("group_id"))
sender=_parse_sender(data.get("sender") or {})
```

**取舍：宁可宽松地收下，也不要因为一个字段缺失丢掉整条消息。**
拼错的字段名不会报错，只会静默变成 `None` —— 用 `Segment.__getattr__`
兜了一层，访问不存在的字段会抛 `AttributeError`。

---

## 3. 为什么事件串行分发

最直觉的写法是「每个事件一个 task，每个 handler 再一个 task」：

```python
asyncio.create_task(self.event_bus.emit(event))
# emit 里
for handler in handlers:
    asyncio.create_task(invoke(handler))
```

两层 task 的结果是顺序完全不可控：群里发一句「/禁言 @某人」，
群管插件禁言了，AI 插件还要回一句「好呀」，娱乐插件再补个表情。
而且没法实现「指令命中后不再闲聊」——后面的 handler 早就跑起来了。

Roselia 改成按优先级串行，handler 返回真值即中断：

```python
for handler in self._handlers:          # 已按 priority 降序
    if not await handler.match(ctx):
        continue
    result = await asyncio.wait_for(handler.callback(ctx), handler.timeout)
    if result:
        return                          # 真值 = 已处理
```

优先级是插件级的，也可以单个 handler 覆盖：

| 优先级 | 谁 | 做什么 |
|---:|---|---|
| 10 | `admin` | 禁言/踢人这类管理指令，命中就结束 |
| 5 | `admin` 欢迎语 | 入群事件 |
| 0 | `basic` `fun` `media` `schedule` `system` | 普通指令 |
| -1 | `chat` | 兜底闲聊 |
| -2 | `admin` 词库 | 关键词自动回复 |
| -3 | `admin` 反刷屏 | 只观察，永远返回 False |
| -5 | `chat` 群名缓存 | 只观察 |

「指令 > 词库 > 闲聊」于是变成了天然属性，不需要每个插件自己判断
「这条消息是不是别人该处理的」。

**代价：慢 handler 会挡住同优先级之后的人。** 两个机制兜住：

1. `timeout`（默认 20 秒），超时记一笔然后跳过
2. 超过 1 秒打一条 `慢 handler` 日志

真正耗时的活（下载、模型调用）在业务层自己 `create_task`。
`chat.py` 就是这么做的：判断完该回，立刻把生成丢到后台。

**取舍：可预测性比理论吞吐重要。** 机器人不是高并发服务，
一秒几十条消息的场景里，串行反而更稳。

---

## 4. 为什么用 SQLite 而不是 Redis

把记忆拆成「Redis 存热会话 + 多个独立 SQLite 存用户/群/摘要/会话」，
会带来三个麻烦：

- **备份是拷一堆文件**，还要保证 Redis 落盘时机
- **跨库没有事务**：写了一半崩溃，事实和对话对不上
- **多一个常驻服务**：装 Redis、配端口、看着它别挂

Roselia 全部塞进一个 `data/roselia.db`：

| 表 | 用途 |
|---|---|
| `messages` | 对话记录（按 `scope` 分片） |
| `messages_fts` | FTS5 全文索引 |
| `facts` | 长期事实（带权重） |
| `impressions` | 对用户/群的主观印象 |
| `sessions` | 会话摘要 + 最近活跃时间 |
| `tasks` | 定时任务 |
| `kv` | 插件状态 |

好处：

- **零外部依赖**。不用装 Redis，不用起服务，`pip install` 完就能跑
- **事务一致**。事实、印象、对话在同一个事务里，不会出现「记忆写了一半」
- **备份就是拷一个文件**

Redis 仍然支持（`memory.redis.enable`），但只用于「多进程共享热会话」这一个场景，
是可选优化而不是必需品。

**取舍：单机够用，多进程要额外配置。** SQLite 在 WAL 模式下的写入性能
（几千 TPS）远超这个场景的实际需求。

---

## 5. 为什么用 FTS5 而不是向量检索

向量检索的吸引力在于「语义」：问「昨天去哪玩了」能召回「爬山」那段。
但在个人机器人这个场景里，它带来的复杂度往往超过收益：

| | 向量检索 | FTS5 |
|---|---|---|
| 依赖 | embedding API（每条要调一次，要钱） | 无 |
| 写入 | 每条消息同步算向量，慢且不可用时会丢 | 纯本地，微秒级 |
| 索引 | 要么暴力扫，要么上 ANN（faiss/hnswlib） | SQLite 自带 |
| 可解释 | 一个 0.83 的相似度，不知道为什么 | 命中哪些词，一目了然 |
| 语义 | 强 | 无 |

**暴力扫描的真实成本。** 假设 1024 维 float32 向量，查询时全量拉取逐条点积：

| 记忆条数 | 单次查询 | 内存峰值 |
|---:|---:|---:|
| 1 万 | 0.4 s | 80 MB |
| 10 万 | 4.3 s | 0.8 GB |
| 70 万 | ~30 s | 3–5 GB |

瓶颈甚至不在点积（只占 4%），而在 `fetchall()` 把几 GB 的 blob 搬进 Python。
要做就得加 ANN 索引或者把向量矩阵常驻内存（70 万条要 2.7 GB），
对一个「翻翻以前聊过什么」的需求来说太重了。

Roselia 用 SQLite 内置的 FTS5：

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

查 `MATCH '"爬山"'` 直接命中，**不需要分词、不需要词表、不需要向量库**。

短查询（< 3 字）trigram 用不了，自动退化成 `LIKE '%词%'` —— 这一步是全表扫描，
所以代码里对超短查询做了长度保护，避免在几十万行的表上做无索引 LIKE。

**取舍：语义检索能力弱于向量，但零依赖、零索引维护、结果可解释。**
真要做语义检索，把 `memory.search()` 换掉就行，接口只有一行。

---

## 6. 为什么前端不打包

预编译的前端框架（Vue/React 的 dist 通常几 MB）有三个隐性成本：

- **改一个字段要重新 build**，还得装 node_modules
- **多一套工具链**，和后端的依赖树完全独立
- **多一个后端**：FastAPI/uvicorn 和协议层的 aiohttp 是两套网络栈、两个事件循环

Roselia 的 WebUI：

- 后端就是 `aiohttp.web.Application`，和协议层共用同一个事件循环和 session
- 前端是 `static/index.html` 一个文件，原生 JS，534 行
- 没有构建步骤，改文本就是改功能

功能上确实不如 Vue 生态丰富，但控制台要的就是「看一眼状态、点一下重载」，
不需要组件库和状态管理。

**取舍：放弃了前端工程化，换来了「改完刷新就生效」。**

---

## 7. 插件加载

```
plugins.dirs = ["plugins", "roselia/builtin"]
        ↓
遍历目录 → 每个 .py 或带 __init__.py 的包
        ↓
importlib.import_module(模块名)     # 模块名 = 相对项目根的路径
        ↓
plugin_of(module)                   # 找 PLUGIN / plugin / plugins / setup()
        ↓
plugin.register(bot)                # handler → bus，tool → registry，schedule → scheduler
```

几个细节：

**模块名从路径推。** `plugins/weather/__init__.py` → `plugins.weather`。
所以 `plugins/` 和 `roselia/builtin/` 必须在项目根下，且项目根在 `sys.path` 里
（`PluginManager.__init__` 会插进去）。

**错误隔离。** 一个插件导入失败不影响其它插件：

```python
try:
    module = importlib.import_module(module_name)
except Exception as exc:
    self._errors[module_name] = f"{type(exc).__name__}: {exc}"
    return []
```

失败信息会出现在 `--check` 报告和 WebUI 的插件列表里，不用翻日志。

**热重载是「卸载 + reload + 重注册」。**

```python
await self.unload(name)              # 摘 handler / tool / schedule
importlib.reload(module)             # 重新执行模块代码
await plugin.register(self.bot)      # 重新挂上
```

注意 `importlib.reload` 不会重置模块级全局变量（比如 `chat._buffers`），
需要清理的写在 `on_shutdown` 里。

**没有分批加载。** 9 个内置插件全部 import 完只要 87ms，
不需要 `batch_size` / `memory_threshold` 这类调度策略。

---

## 8. 错误处理策略

分四层，每层职责不同：

| 层 | 策略 |
|---|---|
| 协议层 | 连接断开 → 指数退避重连（2s → 30s）；API 失败 → 抛 `ProtocolError` |
| 总线层 | handler 抛异常 → 记日志 + 计数，继续下一个 handler |
| 工具层 | 工具抛异常 → 转成字符串回给模型，让它自己决定 |
| 业务层 | `bot.call_api()` 吞掉异常返回 `None` |

`Bot.call_api()` 是刻意的「宽容」：

```python
async def call_api(self, action, **params):
    try:
        return (await self.protocol.call(action, **params)).get("data")
    except ProtocolError as exc:
        log.warning("API 调用失败：%s", exc)
        return None
```

因为业务代码里 90% 的 API 调用失败都无关紧要（禁言失败、拿不到群列表、
协议端不支持某个接口）。每次都写 try/except 太啰嗦。真需要区分时用
`call_api_strict()`，它会把异常抛出来。

---

## 9. 权限模型

判定只看两处来源：**配置里的名单** 和 **协议端给的 `sender.role`**。

| 身份 | 等级 | 判定 | 能力 |
|---|---:|---|---|
| 主人 | 999 | `bot.master` 名单 | 一切，包括重载插件、重启进程 |
| 管理员 | 100 | `bot.admins` 名单 | 群管理 + 高权限工具 |
| 自定义用户 | 0–99 | `设置权限 @某人 N` | 按插件配的等级门槛放行 |
| 群管理 | — | 事件里 `sender.role` 是 owner/admin | 仅本群的群管理指令，不与等级混算 |

群管是**场景身份**不是全局等级 —— A 群的群管到 B 群就是普通成员，
所以单独用 `GROUP_ADMIN` 判定，不折算成数字。

判定代码收敛在 `Context.check()`，插件里不写第二套逻辑。

### 两种表达力

**整数等级**：等级存在 SQLite 的 kv 表里，主人用
`设置权限 @某人 50` 运行时调整，不用改配置、不用重启。插件声明最低等级：

```python
@plugin.tool("generate_image", "生成图片", permission=50)
```

**可组合策略**：`Perm` 支持 `&` `|` `~`：

```python
from roselia import ADMIN, GROUP, GROUP_ADMIN, LEVEL, IN_GROUPS

@plugin.command("内部指令", permission=(ADMIN & IN_GROUPS(123)) | LEVEL(80))
```

判定失败一律按拒绝处理 —— 权限检查里抛异常不能变成放行。
`@plugin.tool()` 和 `@plugin.command()` 都接受同样的 `permission` 参数，
声明都支持字符串 / 整数 / `Perm` 三种写法。

### 三道闸门

**① 群内动作必须有群上下文。** 禁言、踢人、改名片这类动作在私聊里没有目标群，
`_need_group()` 会直接拒掉，而不是拿 `group_id=0` 去调协议端 —— 后者在部分
适配器上会被当成「对 0 号群操作」，行为不可预期。

**② 越级保护。** 群管理不能对主人、管理员或另一个群管理动手。
`_can_act_on()` 做这个检查：管理员能管群员，但管不了比自己高的。

**③ 工具也要权限。** 工具是绕过指令匹配、由模型直接调用的路径，所以
`@plugin.tool(permission="admin")` 声明最低级别：

- 声明阶段：无权限的工具**不会出现在模型的工具列表里**，模型看不见就不会调；
- 调用阶段：模型硬编名字调用时，`ToolRegistry.invoke()` 再拦一次。

两道都要有 —— 只做声明过滤，模型可以从历史上下文里「学到」工具名；
只做调用拦截，模型会反复尝试调用然后收到一串错误，浪费 token。

### 已知边界

**协议端不给 `role` 时，群管权限会直接失效。** Milky 的实现差异较大，
部分版本不带这个字段，`sender.role` 只能退化成 `member` —— 群主也一样被当成普通成员。
这类问题不是攻击，但症状和权限被绕过很像：该管的人管不了。OneBot 侧走
`_parse_sender()` 读 `role`，只要协议端上报了字段就没问题。

**`sender.role` 来自协议端 payload，不做二次校验。** 也就是说，谁能往事件流里
塞一条 `role: "owner"` 的伪造事件，谁就拥有群管权限。这个前提写进了
`tests/test_permissions.py::test_role_in_payload_is_trusted`，改动权限模型时
这条测试会提醒你这个假设还在。

实际风险取决于部署方式：协议端和框架跑在同一台机器上、中间只有本地 WS 时，
这个信任是合理的；如果协议端暴露在公网且没设 `access_token`，那整个模型就不成立。

**WebUI 的默认安全边界是「仅本机」。** 没配 `token` 时只放行回环地址；
如果监听地址不是 `127.0.0.1`，中间件会按来源 IP 再拦一层 ——
否则把 host 改成 `0.0.0.0` 就等于把改配置、清记忆、调工具的能力公开出去。

---

## 10. 启动与内存

启动流程：

```
load_config()           读 YAML，和默认值深合并
setup_logging()
Bot(config)
  ├── Memory.open()     建表、开 WAL、建 FTS 索引
  ├── ToolRegistry / LLMClient / Scheduler
  ├── PluginManager.load_all()     9 个插件，约 30 毫秒
  └── protocol.start()  连 WS 或开监听
WebUI.start()           aiohttp 服务
```

实测（Windows 11 / Python 3.13 / 8 个内置插件 + 1 个示例插件）：

| 指标 | 数值 |
|---|---|
| 冷启动到就绪 | 87 ms |
| 空载内存（RSS） | 52.4 MB |
| 插件 / 工具 / handler | 9 / 15 / 51 |

---

## 11. 已知限制

**Milky 只覆盖基础消息。** 合并转发、表情回应、文件上传没做，
消息段翻译做了文本/图片/语音/视频/@/回复/表情。够日常用，不够完整。

**没有多端接入。** 只有 QQ 一个入口。Telegram / Android / 网页端共享上下文
这套东西涉及虚拟会话路由和身份绑定，复杂度远高于收益，没做。

**没有插件沙箱。** 插件就是 Python 代码，跑在同一个进程里，能碰任何东西。
只装你信任的插件。

**没有消息队列。** 事件从 WS 直接进总线。如果某个 handler 卡 20 秒，
这段时间的事件会堆积在 aiohttp 的缓冲区里。极端场景需要自己在协议层加队列。

**没有多进程。** 单进程单事件循环。要多开就起多个实例，配不同的 `self_id`
和 `webui.port`，Redis 共享记忆。

**语义检索弱。** FTS5 是字面匹配，不懂同义词。要语义就换掉 `memory.search()`。

**RSS 轮询是串行的。** 订阅多了（> 50）会明显变慢。要优化就改成
`asyncio.gather` 并发拉取 + 信号量限流。
