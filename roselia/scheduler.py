"""定时调度器。

两种任务：
1. **函数任务** —— 插件用 ``@plugin.schedule(...)`` 声明，进程内执行，不落库；
2. **提醒任务** —— 用户通过聊天或 WebUI 创建，落库、跨重启存活，
   到点往指定会话发一句话（可选先让模型润色一下）。

cron 只支持标准五段（分 时 日 月 周），够用了；比这更复杂的场景本来
也不该塞进聊天机器人里。
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from roselia.log import get_logger

log = get_logger("scheduler")

__all__ = ["Scheduler", "Task", "next_cron_time", "validate_cron"]


# --------------------------------------------------------------------------- #
# cron
# --------------------------------------------------------------------------- #

def _parse_field(field_text: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field_text.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, _, step_text = part.partition("/")
            step = max(1, int(step_text))
        if part in ("*", "?"):
            start, end = low, high
        elif "-" in part:
            start_text, _, end_text = part.partition("-")
            start, end = int(start_text), int(end_text)
        else:
            start = end = int(part)
        values.update(range(max(low, start), min(high, end) + 1, step))
    return values


def validate_cron(expr: str) -> bool:
    try:
        _compile_cron(expr)
        return True
    except Exception:
        return False


def _compile_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    parts = str(expr).split()
    if len(parts) != 5:
        raise ValueError(f"cron 需要 5 段，收到 {len(parts)} 段：{expr!r}")
    return (
        _parse_field(parts[0], 0, 59),
        _parse_field(parts[1], 0, 23),
        _parse_field(parts[2], 1, 31),
        _parse_field(parts[3], 1, 12),
        _parse_field(parts[4], 0, 6),
    )


def next_cron_time(expr: str, after: float | None = None) -> float:
    """返回下一次命中的时间戳（分钟粒度）。"""
    minutes, hours, days, months, weekdays = _compile_cron(expr)
    current = time.localtime((after or time.time()) + 60)
    start = int(time.mktime((
        current.tm_year, current.tm_mon, current.tm_mday,
        current.tm_hour, current.tm_min, 0, 0, 0, -1,
    )))

    for offset in range(0, 366 * 24 * 60):
        stamp = start + offset * 60
        moment = time.localtime(stamp)
        # Python: 周一=0，cron: 周日=0
        cron_weekday = (moment.tm_wday + 1) % 7
        if (moment.tm_min in minutes and moment.tm_hour in hours
                and moment.tm_mday in days and moment.tm_mon in months
                and cron_weekday in weekdays):
            return float(stamp)
    return 0.0


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #

@dataclass
class Task:
    id: str
    name: str
    plugin: str = ""
    func: Callable | None = None
    cron: str = ""
    every: float = 0.0
    next_run: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    runs: int = 0
    last_error: str = ""

    def compute_next(self, now: float | None = None) -> float:
        now = now or time.time()
        if self.cron:
            return next_cron_time(self.cron, now)
        if self.every > 0:
            return now + self.every
        return 0.0

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "plugin": self.plugin,
            "cron": self.cron,
            "every": self.every,
            "next_run": self.next_run,
            "next_run_text": time.strftime("%m-%d %H:%M", time.localtime(self.next_run))
            if self.next_run else "-",
            "payload": self.payload,
            "enabled": self.enabled,
            "runs": self.runs,
            "last_error": self.last_error,
        }


class Scheduler:
    def __init__(self, config: Any, bot: Any) -> None:
        self.config = config
        self.bot = bot
        self._tasks: dict[str, Task] = {}
        self._loop_task: asyncio.Task | None = None
        self._running = False

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._load_persisted()
        self._running = True
        self._loop_task = asyncio.create_task(self._loop(), name="scheduler")
        log.info("调度器已启动，共 %d 个任务", len(self._tasks))

    async def stop(self) -> None:
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
            self._loop_task = None

    def _load_persisted(self) -> None:
        memory = self.bot.memory
        if memory is None or not memory.ready:
            return
        conn = memory._conn
        if conn is None:
            return
        rows = conn.execute("SELECT * FROM tasks WHERE enabled=1").fetchall()
        for row in rows:
            payload = {}
            try:
                import json
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                pass
            task = Task(
                id=row["id"], name=row["name"], plugin=row["plugin"],
                cron=row["cron"], every=float(row["every"] or 0),
                next_run=float(row["next_run"] or 0), payload=payload,
                enabled=bool(row["enabled"]),
            )
            if task.next_run <= 0:
                task.next_run = task.compute_next()
            self._tasks[task.id] = task

    def _persist(self, task: Task) -> None:
        memory = self.bot.memory
        if memory is None or not memory.ready or memory._conn is None:
            return
        import json
        with memory._lock:
            memory._conn.execute(
                "INSERT INTO tasks (id, name, plugin, cron, every, next_run, payload, enabled, created) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "name=excluded.name, cron=excluded.cron, every=excluded.every, "
                "next_run=excluded.next_run, payload=excluded.payload, enabled=excluded.enabled",
                (task.id, task.name, task.plugin, task.cron, task.every, task.next_run,
                 json.dumps(task.payload, ensure_ascii=False), int(task.enabled), time.time()),
            )
            memory._conn.commit()

    # ------------------------------------------------------------ 注册
    def add(self, *, plugin: str, name: str, func: Callable, cron: str | None = None,
            every: float | None = None) -> Task:
        if cron and not validate_cron(cron):
            log.error("任务 %s 的 cron 无效：%s", name, cron)
            cron = ""
        task = Task(
            id=uuid.uuid4().hex[:10], name=name, plugin=plugin, func=func,
            cron=cron or "", every=float(every or 0),
        )
        task.next_run = task.compute_next()
        self._tasks[task.id] = task
        return task

    def add_prompt(self, name: str, prompt: str, scope: str, *, cron: str | None = None,
                   every: float | None = None, delay: float | None = None,
                   use_llm: bool = False, plugin: str = "scheduler") -> Task | None:
        """创建一个「到点说话」的任务。``delay`` 用于一次性提醒。"""
        if cron and not validate_cron(cron):
            return None
        if not (cron or every or delay):
            return None
        task = Task(
            id=uuid.uuid4().hex[:10], name=name, plugin=plugin,
            cron=cron or "", every=float(every or 0),
            payload={"prompt": prompt, "scope": scope, "use_llm": use_llm,
                     "once": bool(delay)},
        )
        task.next_run = time.time() + float(delay) if delay else task.compute_next()
        self._tasks[task.id] = task
        self._persist(task)
        return task

    def remove(self, task_id: str) -> bool:
        task = self._tasks.pop(task_id, None)
        if task is None:
            return False
        memory = self.bot.memory
        if memory is not None and memory.ready and memory._conn is not None:
            with memory._lock:
                memory._conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
                memory._conn.commit()
        return True

    def remove_plugin(self, plugin: str) -> int:
        names = [t.id for t in self._tasks.values() if t.plugin == plugin and t.func is not None]
        for task_id in names:
            self._tasks.pop(task_id, None)
        return len(names)

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def tasks(self, include_internal: bool = True) -> list[dict[str, Any]]:
        rows = [
            t.describe() for t in self._tasks.values()
            if include_internal or t.func is None
        ]
        return sorted(rows, key=lambda r: r["next_run"])

    def describe(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "count": len(self._tasks),
            "reminders": len([t for t in self._tasks.values() if t.func is None]),
        }

    # ------------------------------------------------------------ 主循环
    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(5)
                now = time.time()
                for task in list(self._tasks.values()):
                    if not task.enabled or task.next_run <= 0 or task.next_run > now:
                        continue
                    task.next_run = task.compute_next(now)
                    if task.func is None:
                        self._persist(task)
                    asyncio.create_task(self._run_task(task))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("调度循环异常")
                await asyncio.sleep(10)

    async def _run_task(self, task: Task) -> None:
        try:
            if task.func is not None:
                result = task.func()
                if inspect.isawaitable(result):
                    await result
            else:
                await self._run_reminder(task)
            task.runs += 1
            task.last_error = ""
        except Exception as exc:
            task.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("任务执行失败：%s", task.name)
        finally:
            if task.payload.get("once"):
                self.remove(task.id)

    async def _run_reminder(self, task: Task) -> None:
        prompt = str(task.payload.get("prompt") or "").strip()
        scope = str(task.payload.get("scope") or "")
        if not prompt or not scope:
            return

        text = prompt
        if task.payload.get("use_llm") and self.bot.llm and self.bot.llm.available:
            try:
                text = await self.bot.llm.ask(
                    f"你要在聊天里发一条定时提醒，内容大意是：{prompt}。"
                    "请写成一两句自然的口语，不要解释，不要加引号。",
                    system="你是一个说话简洁的群友。",
                    max_tokens=120,
                )
            except Exception:
                text = prompt

        kind, _, target = scope.partition(":")
        try:
            target_id = int(target)
        except ValueError:
            return
        if kind == "group":
            await self.bot.send_group(target_id, text)
        else:
            await self.bot.send_private(target_id, text)
        log.info("定时提醒已发送 → %s：%s", scope, text[:40])
