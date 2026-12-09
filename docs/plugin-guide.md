# 插件开发指南

## 1. 插件是什么

一个 Python 模块 + 一个 `Plugin` 实例。放到 `plugins/` 下就会被自动发现。

```
plugins/
├── hello.py              # 单文件插件
└── weather/              # 包插件（需要多个文件时）
    ├── __init__.py       # 在这里定义 plugin
    └── api.py
```

模块里暴露以下任意一个即可被识别：

```python
plugin = Plugin(...)              # 单个
plugins = [p1, p2]                # 多个
def setup() -> Plugin: ...        # 工厂函数
```

`_` 开头的文件会被跳过，方便放私有模块。

---

## 2. 最小插件

```python
from roselia import Context, Plugin

plugin = Plugin("hello", "示例插件", version="1.0")

@plugin.command("你好")
async def hello(ctx: Context):
    """跟我打个招呼"""
    await ctx.reply(f"你好，{ctx.nickname}")
```

- `Plugin(name, description, version, author, priority)`
- `description` 会出现在「帮助」菜单里
- `priority` 决定这个插件的 handler 在总线里的默认优先级（默认 0）

---

## 3. Context

一次事件处理期间的所有句柄都在这里。

### 事件信息

| 属性 | 说明 |
|---|---|
| `ctx.event` | 原始事件对象（`GroupMessageEvent` 等） |
| `ctx.chain` | 消息链（`MessageChain`） |
| `ctx.text` | 含 @ 和占位符的完整文本 |
| `ctx.pure_text` | 只保留纯文本段 |
| `ctx.user_id` / `ctx.group_id` / `ctx.message_id` | 各种 ID |
| `ctx.is_group` / `ctx.is_private` | 会话类型 |
| `ctx.nickname` | 发送者显示名（群名片优先） |
| `ctx.scope` | 会话标识，`group:123` / `private:456` |
| `ctx.command` / `ctx.args` | 命中的指令名与剩余参数 |
| `ctx.match` | 正则匹配结果 |

### 发送

```python
await ctx.send("文本")
await ctx.send([At(123), " 你好"])
await ctx.send(Image(file="a.png"))
await ctx.reply("回复", quote=True, at=True)
await ctx.send_group(999, "发到别的群")
await ctx.send_private(123, "私聊")
```

### 动作

```python
await ctx.recall()                      # 撤回本条
await ctx.mute(600)                     # 禁言自己 10 分钟
await ctx.mute(target_id, 600)
await ctx.poke()                        # 戳一戳
msg = await ctx.get_msg()               # 拉取本条消息详情
```

### 权限

```python
ctx.is_master        # 在 bot.master 里
ctx.is_admin         # 在 bot.admins 里（含 master）
ctx.is_group_admin   # 群主 / 管理员
```

### 组件

```python
ctx.bot          # Bot 实例（call_api / send_group / mute ...）
ctx.config       # 配置
ctx.memory       # 记忆库
ctx.llm          # LLM 客户端
```

---

## 4. 匹配器

### command

```python
@plugin.command("天气", "查天气")
async def weather(ctx):
    city = ctx.args          # "北京"
```

以下写法都会命中：

```
天气
天气 北京
/天气 北京
/天气北京
```

`/` 来自 `bot.prefix` 配置，会自动剥掉。只允许精确匹配时加 `glued=False`：

```python
@plugin.command("帮助", glued=False)   # 「帮助我」不会命中
```

强制要求带前缀：

```python
@plugin.command("重启", require_prefix=True)   # 只有 /重启 生效
```

### keyword

```python
@plugin.keyword("早安", "晚安")
async def greet(ctx): ...
```

### regex

```python
@plugin.regex(r"^(\d{6})$")
async def code(ctx):
    value = ctx.match.group(1)
```

### on（最底层）

```python
@plugin.on(GroupMessageEvent, priority=5, timeout=10)
async def watch(ctx):
    if "广告" in ctx.pure_text:
        await ctx.recall()
        return True     # 中断，后面的 handler 不再执行
    return False        # 放行
```

可用事件：`MessageEvent`（群+私）、`GroupMessageEvent`、`PrivateMessageEvent`、
`GroupIncreaseEvent`、`GroupDecreaseEvent`、`GroupBanEvent`、`GroupRecallEvent`、
`PokeEvent`、`FriendAddEvent`、`FriendRequestEvent`、`GroupRequestEvent`、
`LifecycleEvent`、`HeartbeatEvent`。

### 返回值语义

| 返回 | 效果 |
|---|---|
| `True` | 已处理，中断传播 |
| `False` / `None` | 放行给下一个 handler |

---

## 5. 工具（function calling）

```python
@plugin.tool(name=None, description=None)
async def get_weather(ctx: Context, city: str, days: int = 1) -> str:
    """查询指定城市的天气
    city: 城市名，例如 北京
    days: 查未来几天，默认 1"""
    return "晴，26℃"
```

生成的声明：

```json
{
  "name": "get_weather",
  "description": "查询指定城市的天气",
  "parameters": {
    "type": "object",
    "properties": {
      "city": {"type": "string", "description": "城市名，例如 北京"},
      "days": {"type": "integer", "description": "查未来几天，默认 1"}
    },
    "required": ["city"]
  }
}
```

### 权限

`permission` 支持三种写法，指令和工具通用：

```python
from roselia import ADMIN, GROUP, LEVEL, IN_GROUPS

# 1. 字符串：master / admin / group_admin
@plugin.command("重启", permission="master")
async def restart(ctx: Context): ...

# 2. 整数等级：>= 50（主人 999、admin 100、自定义 0-99）
@plugin.tool("generate_image", "生成图片", permission=50)
async def image(prompt: str) -> str: ...

# 3. 组合策略：& 并且 / | 或者 / ~ 取反
@plugin.command("内部指令",
                permission=(ADMIN & IN_GROUPS(123)) | LEVEL(80))
async def internal(ctx: Context): ...
```

自定义等级用主人指令 `设置权限 @某人 50` 调整，存在 SQLite 里，改完立即生效。

无权限的工具不会出现在模型的工具列表里；模型硬编名字调用也会被拒。
定时任务、启动钩子这类内部调用没有 `ctx`，不受限制。

### 类型映射

| 注解 | JSON Schema |
|---|---|
| `str` | `string` |
| `int` | `integer` |
| `float` | `number` |
| `bool` | `boolean` |
| `list[str]` / `list[int]` | `array` + `items` |
| `dict` | `object` |
| `Literal["a","b"]` | `enum` |
| `str \| None = None` | `string`，非必填 |
| `Annotated[str, "说明"]` | `string` + description |

### 注入参数

`ctx`、`bot`、`config` 三个名字会被自动注入，**不会**出现在 schema 里。
工具函数可以只要其中一个，也可以都不要。

### 返回值

- `str` → 原样
- `dict` / `list` → `json.dumps(ensure_ascii=False)`
- `None` → `"ok"`
- 抛异常 → `"错误：工具 xxx 执行失败（...）"`，模型会看到并自己决定怎么办

### 数量控制

`chat.tools.max`（默认 24）限制单次请求携带多少工具声明。
超量时优先保留「有必填参数」的工具 —— 它们通常更具体。

---

## 6. 消息段

```python
from roselia import (
    Text, Image, At, Face, Reply, Record, Video, File,
    Node, Poke, Dice, Rps, Music, Share, Markdown, Mface,
)

Text("你好")
Image(file="a.png")            # 本地文件 → 自动转 file://
Image(url="https://x/a.png")
Image.from_bytes(data)         # → base64://
Image.from_file("a.jpg")
At(123456) / At("all")
Face(178)
Reply(message_id)
Record(file="a.mp3")
Node(content=[Text("第一行"), Image(file="b.png")], user_id=123, nickname="某人")
```

消息链操作：

```python
chain = ctx.chain
chain.text            # 完整文本
chain.only_text()     # 纯文本
chain.images          # list[Image]
chain.image_urls      # list[str]
chain.ats             # list[At]
chain.reply_id        # 被引用消息 ID
chain.has("image")    # 是否包含某类段
chain.get("image")    # 取出某类段
chain.split(120)      # 按长度拆分
```

---

## 7. 记忆

```python
memory = plugin.bot.memory

# 对话
memory.add_message("group:123", "内容", role="user", user_id=1, name="小明")
memory.history("group:123", limit=20)
memory.clear_scope("group:123")

# 长期事实
memory.add_fact(user_id, "养了一只猫", scope="group:123")
memory.facts(user_id, limit=20)
memory.search_facts("猫", user_id=1)
memory.clear_facts(user_id)

# 主观印象
memory.set_impression(user_id, "user", "说话很直接")
memory.impression(user_id, "user")

# 全文检索
memory.search("爬山", top_k=4)

# 键值（存插件自己的状态最方便）
memory.kv_set("antispam:123", True)
memory.kv_get("antispam:123", False)
```

---

## 8. 定时任务

```python
@plugin.schedule(cron="0 9 * * *")     # 每天 9:00
async def morning():
    await plugin.bot.send_group(123, "早上好")

@plugin.schedule(every=1800)           # 每 30 分钟
async def poll():
    ...

@plugin.schedule(cron="*/10 * * * *", name="自定义名字")
async def custom():
    ...
```

cron 五段：`分 时 日 月 周`，支持 `*`、`*/n`、`a,b`、`a-b`。

一次性提醒（用户侧）：

```python
plugin.bot.scheduler.add_prompt(
    name="提醒：喝水",
    prompt="该喝水了",
    scope="group:123",
    delay=600,          # 10 分钟后
)
```

---

## 9. 生命周期

```python
@plugin.on_startup
async def init():
    plugin.http = await build_client()

@plugin.on_shutdown
async def cleanup():
    await plugin.http.close()
```

启动钩子在 `register()` 里执行（此时 `plugin.bot` 已可用）。
停止钩子在卸载/重载时执行。

---

## 10. 热重载

- **改配置**：保存 `config/roselia.yaml`，2 秒内自动生效
- **改插件**：WebUI 插件页点「重载」，或主人发 `重载 插件名`
- **新增插件**：重启，或 WebUI 里启用

重载会先 `unregister`（摘掉 handler、工具、定时任务），再 `importlib.reload`，
最后重新 `register`。**模块级的全局变量会保留**，需要清理就在 `on_shutdown` 里做。

---

## 11. 几个坑

**不要阻塞事件循环。** 总线是串行的，一个 handler 卡住会拖住同优先级之后的所有人。
重活请 `asyncio.create_task(...)`，或者把 `timeout` 调小。

**超时默认 20 秒。** 超时会被总线记一笔然后跳过，不影响其它 handler。

**群聊里别乱回。** 大多数消息不该触发回复。要么用 `command` / `keyword` 精确匹配，
要么像 `chat` 插件那样判断 @ / 前缀 / 概率。

**`return True` 是有代价的。** 它会让后面所有 handler 都收不到这条消息。
只有真的「处理完了」才返回 `True`。

---

## 12. 调试

```bash
python main.py --log-level DEBUG
```

或者开 WebUI 的「日志」页看实时输出。想单独测某个插件：

```python
# 只加载一个插件，灌一条假事件
from roselia.config import Config
from roselia.core.bot import Bot
from roselia.event.model import GroupMessageEvent, Sender
from roselia.message.chain import MessageChain

config = Config("config/roselia.yaml", root=".").load()
bot = Bot(config)
# ... 见 tests/test_integration.py 里的 FakeProtocol
```
