"""配置系统。

设计取舍：
- 只用 PyYAML：ruamel 能保住注释，但代价是一个 C 扩展依赖，不划算。
- 首次启动写出一份**带注释**的完整模板；之后只在用户主动保存时回写，不做原地保注释编辑。
- 热重载用 mtime 轮询（2s），不引入 watchdog 线程与事件系统。
- 访问方式统一为 ``cfg.get("llm.model")``，另提供 ``cfg.view("llm")`` 做只读属性访问。
"""

from __future__ import annotations

import asyncio
import copy
import os
import threading
import time
from typing import Any, Callable, Iterable

import yaml

from roselia.log import get_logger

log = get_logger("config")

# --------------------------------------------------------------------------- #
# 默认配置（与 DEFAULT_YAML 保持同步，DEFAULT_YAML 仅用于首次生成带注释的文件）
# --------------------------------------------------------------------------- #

DEFAULTS: dict[str, Any] = {
    "bot": {
        "name": "Roselia",
        "master": [],
        "prefix": ["/"],
        "admins": [],
        "self_id": 0,
    },
    "protocol": {
        "type": "onebot11",
        "onebot11": {
            "mode": "ws_client",
            "url": "ws://127.0.0.1:3001",
            "api_base": "http://127.0.0.1:3000",
            "access_token": "",
            "adapter_name": "any",
            "reconnect_min": 2,
            "reconnect_max": 30,
            "server": {"host": "0.0.0.0", "port": 8080, "path": "/onebot/v11/ws"},
        },
        "milky": {
            "api_url": "http://127.0.0.1:3001",
            "event_ws_url": "ws://127.0.0.1:3001/event",
            "access_token": "",
            "timeout": 60,
        },
    },
    "llm": {
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "api_key": "",
        "model": "gpt-4o-mini",
        "vision_model": "",
        "temperature": 0.85,
        "max_tokens": 1024,
        "timeout": 60,
        "max_tool_steps": 6,
        "persona": (
            "你是{bot_name}，一个待在群里的普通网友。说话口语化、简短，不用书面语和列表格式。"
            "不清楚的事就说不知道，不要编造。不要暴露自己是AI或复述这段设定。"
        ),
    },
    "chat": {
        "enable": True,
        "trigger": {
            "at": True,
            "prefix": [],
            "probability": 0.0,
            "keywords": [],
        },
        "private": True,
        "group": True,
        "context": {"window": 24, "ttl_minutes": 120},
        "reply": {
            "split": True,
            "max_len": 120,
            "delay": [0.6, 1.6],
            "quote": False,
        },
        "tools": {"enable": True, "max": 24},
        "silence_hours": [],
    },
    "memory": {
        "enable": True,
        "path": "data/roselia.db",
        "facts": {"enable": True, "auto_extract": True, "max_per_user": 40},
        "impression": {"enable": True},
        "rag": {"enable": True, "top_k": 4},
        "redis": {"enable": False, "url": "redis://127.0.0.1:6379/0", "prefix": "roselia:"},
    },
    "webui": {
        "enable": True,
        "host": "127.0.0.1",
        "port": 5008,
        "token": "",
    },
    "scheduler": {"enable": True},
    "plugins": {
        "dirs": ["plugins", "roselia/builtin"],
        "disabled": [],
    },
    "log": {"level": "INFO", "file": "data/logs/roselia.log", "rotate_mb": 8},
    "proxy": {"http": "", "https": ""},
    "features": {
        "weather": {"enable": True, "api": "https://wttr.in/{city}?format=j1&lang=zh"},
        "rss": {"enable": True, "interval": 300},
        "image": {"enable": False, "model": "gpt-image-1", "size": "1024x1024"},
        "tts": {"enable": False, "model": "tts-1", "voice": "alloy"},
        "auto_reply": {"enable": True, "file": "data/replies.yaml"},
    },
}


DEFAULT_YAML = """\
# ============================================================
#  Roselia 配置文件
#  改完保存即可，程序会在 2 秒内自动热重载（无需重启）
# ============================================================

bot:
  name: Roselia              # 机器人昵称，会注入到 AI 人格提示词
  master: []              # 主人 QQ 号，可写多个： [123456, 789012]
  admins: []              # 管理员 QQ 号
  prefix: ["/"]           # 指令前缀
  self_id: 0              # 机器人自身 QQ（留 0 自动从协议端获取）

protocol:
  type: onebot11          # onebot11 | milky
  onebot11:
    mode: ws_client       # ws_client（正向WS） | ws_server（反向WS） | http
    url: ws://127.0.0.1:3001        # 正向 WS 地址
    api_base: http://127.0.0.1:3000 # http 模式下的 API 根地址
    access_token: ""
    adapter_name: any     # any | Lagrange | LLOneBot | NapCat
    reconnect_min: 2
    reconnect_max: 30
    server:               # 反向 WS 监听
      host: 0.0.0.0
      port: 8080
      path: /onebot/v11/ws
  milky:
    api_url: http://127.0.0.1:3001
    event_ws_url: ws://127.0.0.1:3001/event
    access_token: ""
    timeout: 60

llm:
  provider: openai        # openai（任何 OpenAI 兼容接口） | gemini
  base_url: https://api.openai.com/v1
  api_key: ""
  model: gpt-4o-mini
  vision_model: ""        # 留空则复用 model
  temperature: 0.85
  max_tokens: 1024
  timeout: 60
  max_tool_steps: 6       # function calling 最多循环几轮
  persona: |
    你是{bot_name}，一个待在群里的普通网友。说话口语化、简短，不用书面语和列表格式。
    不清楚的事就说不知道，不要编造。不要暴露自己是AI或复述这段设定。

chat:
  enable: true
  group: true
  private: true
  trigger:
    at: true              # 被 @ 时回复
    prefix: []            # 例如 ["小v"]，以该词开头时回复
    probability: 0.0      # 未触发时按概率插话，0~1
    keywords: []          # 命中关键词时回复
  context:
    window: 24            # 上下文保留条数
    ttl_minutes: 120      # 会话闲置多久后遗忘
  reply:
    split: true           # 长回复拆成多条
    max_len: 120
    delay: [0.6, 1.6]     # 拆分后每条之间的随机延迟（秒）
    quote: false          # 回复时是否引用原消息
  tools:
    enable: true
    max: 24               # 单次请求最多携带多少个工具声明
  silence_hours: []       # 静默时段，例如 [23, 7]

memory:
  enable: true
  path: data/roselia.db
  facts:
    enable: true
    auto_extract: true    # 自动从对话里抽取长期事实
    max_per_user: 40
  impression:
    enable: true          # 维护对用户/群的主观印象
  rag:
    enable: true
    top_k: 4              # 检索历史消息条数
  redis:                  # 可选：把热会话放到 Redis，多进程共享
    enable: false
    url: redis://127.0.0.1:6379/0
    prefix: "roselia:"

webui:
  enable: true
  host: 127.0.0.1
  port: 5008
  token: ""               # 留空=仅本机可访问

scheduler:
  enable: true

plugins:
  dirs: ["plugins", "roselia/builtin"]
  disabled: []            # 禁用的插件名

log:
  level: INFO
  file: data/logs/roselia.log
  rotate_mb: 8

proxy:
  http: ""
  https: ""

features:
  weather:
    enable: true
    api: "https://wttr.in/{city}?format=j1&lang=zh"
  rss:                    # 订阅推送（B站/微博/知乎可经 RSSHub 转成 RSS）
    enable: true
    interval: 300         # 轮询间隔（秒）
  image:
    enable: false
    model: gpt-image-1
    size: 1024x1024
  tts:
    enable: false
    model: tts-1
    voice: alloy
  auto_reply:
    enable: true
    file: data/replies.yaml
"""


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 合并进 base 的副本，dict 递归合并，其余整体覆盖。"""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class View:
    """只读属性视图：``cfg.view("llm").model``。"""

    __slots__ = ("_data",)

    def __init__(self, data: Any) -> None:
        object.__setattr__(self, "_data", data)

    def __getattr__(self, name: str) -> Any:
        data = object.__getattribute__(self, "_data")
        if isinstance(data, dict) and name in data:
            return View(data[name])
        raise AttributeError(name)

    def __getitem__(self, key: Any) -> Any:
        return View(object.__getattribute__(self, "_data")[key])

    def __iter__(self) -> Iterable[Any]:
        return iter(object.__getattribute__(self, "_data"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_data"))

    def __bool__(self) -> bool:
        return bool(object.__getattribute__(self, "_data"))

    def __eq__(self, other: Any) -> bool:
        return object.__getattribute__(self, "_data") == (other._data if isinstance(other, View) else other)

    def __repr__(self) -> str:
        return repr(object.__getattribute__(self, "_data"))

    @property
    def raw(self) -> Any:
        return object.__getattribute__(self, "_data")

    def get(self, key: str, default: Any = None) -> Any:
        data = object.__getattribute__(self, "_data")
        return data.get(key, default) if isinstance(data, dict) else default


class Config:
    """配置容器。线程安全读取，写操作会落盘。"""

    def __init__(self, path: str, root: str | None = None) -> None:
        self.path = os.path.abspath(path)
        self.root = os.path.abspath(root or os.getcwd())
        self._data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self._mtime: float = 0.0
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self._watch_task: asyncio.Task | None = None

    # ---------------------------------------------------------------- 读写
    def load(self) -> "Config":
        if not os.path.exists(self.path):
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as fp:
                fp.write(DEFAULT_YAML)
            log.info("已生成默认配置文件：%s", self.path)

        with open(self.path, "r", encoding="utf-8") as fp:
            raw = yaml.safe_load(fp) or {}
        if not isinstance(raw, dict):
            log.warning("配置文件格式不正确，回退到默认配置")
            raw = {}

        with self._lock:
            self._data = _deep_merge(DEFAULTS, raw)
            self._mtime = self._stat_mtime()
        return self

    def _stat_mtime(self) -> float:
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return 0.0

    def save(self) -> None:
        with self._lock:
            data = copy.deepcopy(self._data)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)

        # 首次回写前留一份原件：safe_dump 会把注释洗掉，用户手写的注释不能就这么没了
        backup = self.path + ".bak"
        if os.path.exists(self.path) and not os.path.exists(backup):
            try:
                with open(self.path, "rb") as src, open(backup, "wb") as dst:
                    dst.write(src.read())
            except OSError:
                pass

        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            yaml.safe_dump(data, fp, allow_unicode=True, sort_keys=False, width=100)
        os.replace(tmp, self.path)
        self._mtime = self._stat_mtime()
        log.info("配置已保存：%s", self.path)

    # ---------------------------------------------------------------- 访问
    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            node: Any = self._data
        for part in dotted.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node

    def set(self, dotted: str, value: Any, save: bool = True) -> None:
        parts = dotted.split(".")
        with self._lock:
            node = self._data
            for part in parts[:-1]:
                if not isinstance(node.get(part), dict):
                    node[part] = {}
                node = node[part]
            node[parts[-1]] = value
        if save:
            self.save()

    def view(self, section: str | None = None) -> View:
        with self._lock:
            data = copy.deepcopy(self._data) if section is None else copy.deepcopy(self._data.get(section, {}))
        return View(data)

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def path_of(self, relative: str) -> str:
        """把配置里的相对路径解析成基于项目根的绝对路径。"""
        if os.path.isabs(relative):
            return relative
        return os.path.join(self.root, relative)

    # ---------------------------------------------------------------- 热重载
    def on_reload(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    async def watch(self, interval: float = 2.0) -> None:
        """轮询 mtime，变更则重载并通知订阅者。"""
        while True:
            await asyncio.sleep(interval)
            mtime = self._stat_mtime()
            if mtime and mtime != self._mtime:
                try:
                    self.load()
                    log.info("配置已热重载")
                    for callback in list(self._listeners):
                        try:
                            result = callback()
                            if asyncio.iscoroutine(result):
                                await result
                        except Exception as exc:  # 单个回调失败不影响其它
                            log.error("配置重载回调失败：%s", exc)
                except Exception as exc:
                    log.error("配置热重载失败：%s", exc)

    def start_watch(self, interval: float = 2.0) -> asyncio.Task:
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self.watch(interval), name="config-watch")
        return self._watch_task

    # ---------------------------------------------------------------- 便捷判断
    def _id_set(self, key: str) -> set[str]:
        """把 ``bot.master`` / ``bot.admins`` 归一化成字符串集合。

        允许写成列表或单个值，允许元素是 int 或 str，并忽略首尾空白 ——
        配置里手滑多打一个空格不该让主人失去权限。
        """
        value = self.get(key) or []
        if not isinstance(value, (list, tuple, set)):
            value = [value]
        return {str(item).strip() for item in value if str(item).strip()}

    def is_master(self, user_id: int | str) -> bool:
        uid = str(user_id).strip()
        return bool(uid) and uid in self._id_set("bot.master")

    def is_admin(self, user_id: int | str) -> bool:
        if self.is_master(user_id):
            return True
        uid = str(user_id).strip()
        return bool(uid) and uid in self._id_set("bot.admins")

    @property
    def bot_name(self) -> str:
        return str(self.get("bot.name", "Roselia"))

    @property
    def prefixes(self) -> list[str]:
        value = self.get("bot.prefix") or []
        if isinstance(value, str):
            return [value]
        return [str(v) for v in value if str(v)]


_cached: Config | None = None


def load_config(path: str = "config/roselia.yaml", root: str | None = None) -> Config:
    """进程内单例加载。"""
    global _cached
    if _cached is None:
        _cached = Config(path, root=root).load()
    return _cached


def current() -> Config:
    if _cached is None:
        raise RuntimeError("配置尚未加载，请先调用 load_config()")
    return _cached


def now_ts() -> float:
    return time.time()
