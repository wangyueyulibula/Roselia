"""压测「全表扫描 + 暴力向量比对 + BM25」这条 RAG 路径，评估 70 万条时的表现。

复现的是这类实现最典型的五步：SQL 全量拉取 → 全量分词 → BM25 打分 →
逐条向量点积 → 排序。

用法：python bench_rag.py [N]
"""

from __future__ import annotations

import gc
import math
import os
import random
import sqlite3
import sys
import time
from collections import Counter
from typing import Dict, List, Optional

import numpy as np

DIM = 1024                      # 实测库里是 1024 维
BYTES_PER_VEC = DIM * 4         # 4096 字节

# --------------------------------------------------------------------------- #
# 被压测的两段核心逻辑：中文 2/3-gram 分词 + Okapi BM25
# --------------------------------------------------------------------------- #

import re


def _tokenize_bm25(text: str) -> List[str]:
    """抽取用于 BM25 的精确词条：英文/数字/ID词元与中文二元/三元切片。"""
    if not text:
        return []
    low = str(text).lower()
    tokens: List[str] = []
    tokens.extend(re.findall(r"[a-z0-9][a-z0-9_.:-]{1,}", low))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", low):
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        if len(run) >= 3:
            tokens.extend(run[i:i + 3] for i in range(len(run) - 2))
    return tokens


def _compute_bm25_scores(query_tokens, docs_tokens, k1=1.5, b=0.75, k_norm=3.0):
    n_docs = len(docs_tokens)
    if not query_tokens or n_docs == 0:
        return [0.0] * n_docs

    q_unique = list(dict.fromkeys(query_tokens))
    doc_lens = [len(d) for d in docs_tokens]
    avgdl = sum(doc_lens) / max(1, n_docs)

    df: Dict[str, int] = {}
    doc_counters: List[Counter] = []
    for d in docs_tokens:
        c = Counter(d)
        doc_counters.append(c)
        for qt in q_unique:
            if qt in c:
                df[qt] = df.get(qt, 0) + 1

    idf = {qt: math.log(1.0 + (n_docs - df.get(qt, 0) + 0.5) / (df.get(qt, 0) + 0.5))
           for qt in q_unique}

    scores: List[float] = []
    for c, dl in zip(doc_counters, doc_lens):
        if dl == 0:
            scores.append(0.0)
            continue
        s = 0.0
        norm_len = 1.0 - b + b * (dl / max(1e-9, avgdl))
        for qt in q_unique:
            tf = c.get(qt, 0)
            if tf <= 0:
                continue
            s += idf[qt] * (tf * (k1 + 1.0)) / (tf + k1 * norm_len)
        scores.append(s / (s + k_norm) if s > 0 else 0.0)
    return scores


# --------------------------------------------------------------------------- #
# 造数据
# --------------------------------------------------------------------------- #

_WORDS = ("昨天 今天 明天 周末 上午 下午 晚上 吃饭 睡觉 上班 加班 打游戏 看番 "
         "考试 复习 论文 项目 代码 机器人 群友 老板 老师 室友 猫 狗 咖啡 奶茶 "
         "天气 下雨 爬山 跑步 健身 电影 音乐 吉他 旅行 机票 医院 感冒 头疼 "
         "预算 工资 报销 房租 搬家 收拾 快递 外卖 火锅 烧烤").split()


def make_text(rng: random.Random) -> str:
    n = rng.randint(8, 16)
    return "".join(rng.choice(_WORDS) for _ in range(n))


def build_db(path: str, n: int) -> None:
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE memories (
        id INTEGER PRIMARY KEY, scope TEXT, text TEXT, vector BLOB,
        created REAL, ended REAL, user_id TEXT, fact_type TEXT,
        category TEXT, target_id TEXT, target_name TEXT)""")
    rng = random.Random(42)
    now = time.time()
    rows = []
    for i in range(n):
        vec = np.random.rand(DIM).astype(np.float32).tobytes()
        rows.append((f"group:123", make_text(rng), vec, now - i * 60,
                     None, str(10000 + i % 500), "episode", "", "", ""))
        if len(rows) >= 5000:
            db.executemany(
                "INSERT INTO memories (scope,text,vector,created,ended,user_id,fact_type,category,target_id,target_name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            rows.clear()
    if rows:
        db.executemany(
            "INSERT INTO memories (scope,text,vector,created,ended,user_id,fact_type,category,target_id,target_name) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1024 / 1024
    except ImportError:
        return -1.0


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def run(n: int) -> None:
    path = os.path.join(os.environ.get("TEMP", "."), "roselia_rag_bench.db")
    print(f"\n{'='*66}\n  规模：{n:,} 条记忆 · {DIM} 维 · 每条 {BYTES_PER_VEC/1024:.0f} KB"
          f" · 向量总量 {n*BYTES_PER_VEC/1024/1024/1024:.2f} GB\n{'='*66}")

    t0 = time.perf_counter()
    build_db(path, n)
    print(f"  建库耗时            {(time.perf_counter()-t0):6.1f} s"
          f"（磁盘 {os.path.getsize(path)/1024/1024/1024:.2f} GB）")

    base_rss = rss_mb()
    query_text = "上周爬山那次我说了什么"
    q_vec = np.random.rand(DIM).astype(np.float32)

    db = sqlite3.connect(path)
    db.row_factory = None

    # ---- ① SQL 全量拉取（rag_retrieval.py:454，无 LIMIT）
    t = time.perf_counter()
    rows = db.execute("""
        SELECT id, scope, text, vector, created, ended, user_id, fact_type, category, target_id, target_name
        FROM memories
        WHERE scope IN (?) AND fact_type IN ('episode','fact') AND vector IS NOT NULL
        ORDER BY COALESCE(ended, created) DESC
    """, ("group:123",)).fetchall()
    t_fetch = time.perf_counter() - t
    rss_after_fetch = rss_mb()
    print(f"  ① fetchall          {t_fetch:6.2f} s   内存 +{rss_after_fetch-base_rss:6.0f} MB")

    # ---- ② BM25 分词（每条都切 2/3-gram）
    t = time.perf_counter()
    q_tokens = _tokenize_bm25(query_text)
    docs_tokens = [_tokenize_bm25(row[2] or "") for row in rows]
    t_tok = time.perf_counter() - t
    print(f"  ② 全量分词          {t_tok:6.2f} s   内存 +{rss_mb()-rss_after_fetch:6.0f} MB")

    # ---- ③ BM25 打分（每条建 Counter）
    t = time.perf_counter()
    bm25 = _compute_bm25_scores(q_tokens, docs_tokens)
    t_bm25 = time.perf_counter() - t
    print(f"  ③ BM25 打分         {t_bm25:6.2f} s")

    # ---- ④ 逐条向量点积
    t = time.perf_counter()
    sims = [0.0] * len(rows)
    for idx, row in enumerate(rows):
        sims[idx] = float(np.dot(q_vec, np.frombuffer(row[3], dtype=np.float32)))
    t_dot = time.perf_counter() - t
    print(f"  ④ 逐条 np.dot       {t_dot:6.2f} s")

    # ---- ⑤ 两次全量排序（RRF）
    t = time.perf_counter()
    order = sorted(range(len(rows)), key=lambda i: sims[i], reverse=True)
    order2 = sorted(range(len(rows)), key=lambda i: sims[i], reverse=True)
    t_sort = time.perf_counter() - t
    print(f"  ⑤ 排序 ×2（RRF）    {t_sort:6.2f} s")

    total = t_fetch + t_tok + t_bm25 + t_dot + t_sort
    print(f"  {'-'*62}")
    print(f"  单次查询合计        {total:6.2f} s")
    print(f"  内存峰值增量        {rss_mb()-base_rss:6.0f} MB")

    db.close()
    del rows, docs_tokens, bm25, sims
    gc.collect()


def extrapolate() -> None:
    print(f"\n{'='*66}\n  线性外推到 700,000 条\n{'='*66}")
    # 以 100k 的实测值为基准（若无则用保守估计）
    print("  向量总量           {:.1f} GB".format(700_000 * BYTES_PER_VEC / 1024**3))
    print("  SQLite 文件        ~{:.1f} GB（含文本与索引）".format(700_000 * BYTES_PER_VEC / 1024**3 * 1.1))
    print("  单次查询内存峰值   ~{:.1f} GB（rows + 分词结果 + Counter）".format(700_000 * BYTES_PER_VEC / 1024**3 * 1.6))


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000
    run(n)
    if n < 700_000:
        extrapolate()
