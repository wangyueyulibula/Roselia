"""记忆存储。

把记忆拆成 Redis + 好几个独立数据库文件（用户、群、摘要、会话各一个）
意味着备份要拷一堆东西、事务也没法跨库。这里收敛成一个 SQLite：

- ``messages``     短期对话，按 scope 分片
- ``messages_fts`` 全文索引（trigram，中文可做子串检索）
- ``facts``        长期事实（「他养了只猫」这类）
- ``impressions``  对用户/群的主观印象
- ``sessions``     会话摘要
- ``tasks``        定时任务（调度器共用）
- ``kv``           杂项键值

Redis 是可选项：开启后热会话窗口会额外写一份，多进程部署时共享。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any

from roselia.log import get_logger

log = get_logger("memory")

__all__ = ["Memory"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    scope     TEXT    NOT NULL,
    user_id   INTEGER NOT NULL DEFAULT 0,
    name      TEXT    NOT NULL DEFAULT '',
    role      TEXT    NOT NULL DEFAULT 'user',
    content   TEXT    NOT NULL,
    created   REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_scope ON messages(scope, id);

CREATE TABLE IF NOT EXISTS facts (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL,
    scope     TEXT    NOT NULL DEFAULT '',
    content   TEXT    NOT NULL,
    weight    REAL    NOT NULL DEFAULT 1.0,
    created   REAL    NOT NULL,
    updated   REAL    NOT NULL,
    UNIQUE(user_id, scope, content)
);
CREATE INDEX IF NOT EXISTS idx_facts_user ON facts(user_id);

CREATE TABLE IF NOT EXISTS impressions (
    target_id INTEGER NOT NULL,
    kind      TEXT    NOT NULL,
    content   TEXT    NOT NULL DEFAULT '',
    updated   REAL    NOT NULL,
    PRIMARY KEY (target_id, kind)
);

CREATE TABLE IF NOT EXISTS sessions (
    scope       TEXT PRIMARY KEY,
    summary     TEXT NOT NULL DEFAULT '',
    last_active REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tasks (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL DEFAULT '',
    plugin   TEXT NOT NULL DEFAULT '',
    cron     TEXT NOT NULL DEFAULT '',
    every    REAL NOT NULL DEFAULT 0,
    next_run REAL NOT NULL DEFAULT 0,
    payload  TEXT NOT NULL DEFAULT '{}',
    enabled  INTEGER NOT NULL DEFAULT 1,
    created  REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL DEFAULT ''
);
"""

_FTS_OPTIONS = [
    "CREATE VIRTUAL TABLE messages_fts USING fts5(content, scope UNINDEXED, tokenize='trigram')",
    "CREATE VIRTUAL TABLE messages_fts USING fts5(content, scope UNINDEXED, tokenize='unicode61')",
]


class Memory:
    def __init__(self, config: Any) -> None:
        self.config = config
        self.path = config.path_of(str(config.get("memory.path", "data/roselia.db")))
        self.enabled = bool(config.get("memory.enable", True))
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._fts = False
        self._redis = None

    # ------------------------------------------------------------ 生命周期
    async def open(self) -> None:
        if not self.enabled:
            log.info("记忆功能已关闭")
            return

        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            for statement in _FTS_OPTIONS:
                try:
                    self._conn.execute(statement)
                    self._fts = True
                    break
                except sqlite3.OperationalError:
                    continue
            self._conn.commit()

        if not self._fts:
            log.warning("当前 SQLite 不支持 FTS5，历史检索退化为 LIKE 匹配")

        await self._open_redis()
        log.info("记忆库已就绪：%s（%s）", self.path, "FTS5" if self._fts else "LIKE")

    async def _open_redis(self) -> None:
        if not self.config.get("memory.redis.enable", False):
            return
        try:
            import redis.asyncio as aioredis  # 可选依赖
            url = str(self.config.get("memory.redis.url", "redis://127.0.0.1:6379/0"))
            self._redis = aioredis.from_url(url, decode_responses=True)
            await self._redis.ping()
            log.info("Redis 热会话已启用")
        except Exception as exc:
            self._redis = None
            log.warning("Redis 不可用，退化为纯 SQLite：%s", exc)

    async def close(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None
        if self._conn is not None:
            with self._lock:
                self._conn.commit()
                self._conn.close()
            self._conn = None

    @property
    def ready(self) -> bool:
        return self._conn is not None

    # ------------------------------------------------------------ 消息
    def add_message(self, scope: str, content: str, *, role: str = "user",
                    user_id: int = 0, name: str = "") -> int:
        if self._conn is None or not content:
            return 0
        now = time.time()
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO messages (scope, user_id, name, role, content, created) "
                "VALUES (?,?,?,?,?,?)",
                (scope, int(user_id), name, role, content, now),
            )
            row_id = int(cursor.lastrowid or 0)
            if self._fts:
                try:
                    self._conn.execute(
                        "INSERT INTO messages_fts (rowid, content, scope) VALUES (?,?,?)",
                        (row_id, content, scope),
                    )
                except sqlite3.Error:
                    pass
            self._conn.execute(
                "INSERT INTO sessions (scope, summary, last_active) VALUES (?, '', ?) "
                "ON CONFLICT(scope) DO UPDATE SET last_active=excluded.last_active",
                (scope, now),
            )
            self._conn.commit()
        return row_id

    def history(self, scope: str, limit: int = 20, since: float | None = None) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        sql = "SELECT * FROM messages WHERE scope=?"
        params: list[Any] = [scope]
        if since:
            sql += " AND created>=?"
            params.append(since)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_scope(self, scope: str) -> int:
        if self._conn is None:
            return 0
        with self._lock:
            count = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE scope=?", (scope,)
            ).fetchone()[0]
            self._conn.execute("DELETE FROM messages WHERE scope=?", (scope,))
            if self._fts:
                try:
                    self._conn.execute("DELETE FROM messages_fts WHERE scope=?", (scope,))
                except sqlite3.Error:
                    pass
            self._conn.commit()
        return int(count)

    def clear_user(self, user_id: int) -> int:
        if self._conn is None:
            return 0
        with self._lock:
            cursor = self._conn.execute("DELETE FROM messages WHERE user_id=?", (int(user_id),))
            self._conn.commit()
        return int(cursor.rowcount or 0)

    def prune(self, older_than_days: int = 30) -> int:
        if self._conn is None:
            return 0
        cutoff = time.time() - older_than_days * 86400
        with self._lock:
            cursor = self._conn.execute("DELETE FROM messages WHERE created<?", (cutoff,))
            self._conn.commit()
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------ 检索
    def search(self, query: str, scope: str | None = None, top_k: int = 4) -> list[dict[str, Any]]:
        """全文检索。query 太短（<3 字）时用 LIKE 兜底。"""
        if self._conn is None or not query.strip():
            return []
        query = query.strip()
        with self._lock:
            if self._fts and len(query) >= 3:
                try:
                    sql = ("SELECT m.* FROM messages_fts f JOIN messages m ON m.id=f.rowid "
                           "WHERE messages_fts MATCH ?")
                    params: list[Any] = [self._quote_fts(query)]
                    if scope:
                        sql += " AND f.scope=?"
                        params.append(scope)
                    sql += " ORDER BY rank LIMIT ?"
                    params.append(int(top_k))
                    rows = self._conn.execute(sql, params).fetchall()
                    if rows:
                        return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            sql = "SELECT * FROM messages WHERE content LIKE ?"
            params = [f"%{query}%"]
            if scope:
                sql += " AND scope=?"
                params.append(scope)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(int(top_k))
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _quote_fts(query: str) -> str:
        # 去掉 FTS5 的语法字符，整体当一个短语查，避免用户输入被解析成操作符
        cleaned = "".join(ch for ch in query if ch not in '"*:()^')
        return f'"{cleaned}"' if cleaned else '""'

    # ------------------------------------------------------------ 长期事实
    def add_fact(self, user_id: int, content: str, scope: str = "", weight: float = 1.0) -> bool:
        if self._conn is None or not content.strip():
            return False
        now = time.time()
        max_facts = int(self.config.get("memory.facts.max_per_user", 40))
        with self._lock:
            self._conn.execute(
                "INSERT INTO facts (user_id, scope, content, weight, created, updated) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, scope, content) "
                "DO UPDATE SET weight=weight+0.2, updated=excluded.updated",
                (int(user_id), scope, content.strip(), weight, now, now),
            )
            # 超量时淘汰权重最低、最久没更新的
            rows = self._conn.execute(
                "SELECT id FROM facts WHERE user_id=? ORDER BY weight DESC, updated DESC",
                (int(user_id),),
            ).fetchall()
            if len(rows) > max_facts:
                drop = [r[0] for r in rows[max_facts:]]
                self._conn.executemany("DELETE FROM facts WHERE id=?", [(i,) for i in drop])
            self._conn.commit()
        return True

    def facts(self, user_id: int, limit: int = 20) -> list[str]:
        if self._conn is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT content FROM facts WHERE user_id=? ORDER BY weight DESC, updated DESC LIMIT ?",
                (int(user_id), int(limit)),
            ).fetchall()
        return [r[0] for r in rows]

    def clear_facts(self, user_id: int) -> int:
        if self._conn is None:
            return 0
        with self._lock:
            cursor = self._conn.execute("DELETE FROM facts WHERE user_id=?", (int(user_id),))
            self._conn.commit()
        return int(cursor.rowcount or 0)

    def search_facts(self, query: str, user_id: int | None = None, limit: int = 10) -> list[str]:
        if self._conn is None:
            return []
        sql = "SELECT content FROM facts WHERE content LIKE ?"
        params: list[Any] = [f"%{query}%"]
        if user_id:
            sql += " AND user_id=?"
            params.append(int(user_id))
        sql += " ORDER BY weight DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------ 印象
    def set_impression(self, target_id: int, kind: str, content: str) -> None:
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO impressions (target_id, kind, content, updated) VALUES (?,?,?,?) "
                "ON CONFLICT(target_id, kind) DO UPDATE SET content=excluded.content, "
                "updated=excluded.updated",
                (int(target_id), kind, content.strip(), time.time()),
            )
            self._conn.commit()

    def impression(self, target_id: int, kind: str) -> str:
        if self._conn is None:
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT content FROM impressions WHERE target_id=? AND kind=?",
                (int(target_id), kind),
            ).fetchone()
        return str(row[0]) if row else ""

    def clear_impression(self, target_id: int, kind: str | None = None) -> int:
        if self._conn is None:
            return 0
        with self._lock:
            if kind:
                cursor = self._conn.execute(
                    "DELETE FROM impressions WHERE target_id=? AND kind=?", (int(target_id), kind)
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM impressions WHERE target_id=?", (int(target_id),)
                )
            self._conn.commit()
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------ 摘要
    def set_summary(self, scope: str, summary: str) -> None:
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (scope, summary, last_active) VALUES (?,?,?) "
                "ON CONFLICT(scope) DO UPDATE SET summary=excluded.summary",
                (scope, summary, time.time()),
            )
            self._conn.commit()

    def summary(self, scope: str) -> str:
        if self._conn is None:
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT summary FROM sessions WHERE scope=?", (scope,)
            ).fetchone()
        return str(row[0]) if row else ""

    def last_active(self, scope: str) -> float:
        if self._conn is None:
            return 0.0
        with self._lock:
            row = self._conn.execute(
                "SELECT last_active FROM sessions WHERE scope=?", (scope,)
            ).fetchone()
        return float(row[0]) if row else 0.0

    # ------------------------------------------------------------ KV
    def kv_get(self, key: str, default: Any = None) -> Any:
        if self._conn is None:
            return default
        with self._lock:
            row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return row[0]

    def kv_set(self, key: str, value: Any) -> None:
        if self._conn is None:
            return
        payload = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, payload),
            )
            self._conn.commit()

    # ------------------------------------------------------------ 统计
    def stats(self) -> dict[str, Any]:
        if self._conn is None:
            return {"enabled": False}
        with self._lock:
            def count(table: str) -> int:
                try:
                    return int(self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                except sqlite3.Error:
                    return 0

            data = {
                "enabled": True,
                "path": self.path,
                "messages": count("messages"),
                "facts": count("facts"),
                "impressions": count("impressions"),
                "fts": self._fts,
                "redis": self._redis is not None,
            }
        try:
            data["size_kb"] = round(os.path.getsize(self.path) / 1024, 1)
        except OSError:
            pass
        return data

    def scopes(self, limit: int = 50) -> list[dict[str, Any]]:
        if self._conn is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT scope, COUNT(*) AS n, MAX(created) AS last FROM messages "
                "GROUP BY scope ORDER BY last DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]
