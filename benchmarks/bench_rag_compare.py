"""对比三种召回方案在 10 万条规模下的实测。

A. 现状：全表拉取 + 逐条 dot + 全量 BM25
B. 两阶段：FTS5 倒排预筛到 N 条，再走原来的向量 + BM25
C. 矩阵缓存：向量常驻内存，一次 matmul
"""

from __future__ import annotations

import math
import os
import sqlite3
import time

import numpy as np

from bench_rag import DIM, _compute_bm25_scores, _tokenize_bm25, rss_mb

DB = os.path.join(os.environ.get("TEMP", "."), "roselia_rag_bench.db")
QUERY = ""  # 运行时从库里取一条真实文本，保证有命中


def pipeline(rows, q_vec, q_tokens):
    docs_tokens = [_tokenize_bm25(r[2] or "") for r in rows]
    bm25 = _compute_bm25_scores(q_tokens, docs_tokens)
    sims = [float(np.dot(q_vec, np.frombuffer(r[3], dtype=np.float32))) for r in rows]
    order = sorted(range(len(rows)), key=lambda i: sims[i], reverse=True)
    return order[:4], bm25


def main() -> None:
    if not os.path.exists(DB):
        raise SystemExit("先跑：python bench_rag.py 100000")

    db = sqlite3.connect(DB)
    n = db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    global QUERY
    QUERY = db.execute("SELECT text FROM memories LIMIT 1 OFFSET 777").fetchone()[0][:9]
    print(f"查询词（取自库内真实文本）：{QUERY!r}")
    q_vec = np.random.rand(DIM).astype(np.float32)
    q_tokens = _tokenize_bm25(QUERY)
    print(f"\n库：{n:,} 条\n")

    # ---------------- A. 现状 ----------------
    base = rss_mb()
    t = time.perf_counter()
    rows = db.execute("""SELECT id, scope, text, vector, created, ended, user_id,
                                fact_type, category, target_id, target_name
                         FROM memories WHERE scope IN (?) AND vector IS NOT NULL
                         ORDER BY COALESCE(ended, created) DESC""", ("group:123",)).fetchall()
    t_fetch = time.perf_counter() - t
    t = time.perf_counter()
    top, _ = pipeline(rows, q_vec, q_tokens)
    t_calc = time.perf_counter() - t
    print(f"A 现状（全表扫描）     拉取 {t_fetch:5.2f}s + 计算 {t_calc:5.2f}s"
          f" = {t_fetch+t_calc:5.2f}s   内存 +{rss_mb()-base:5.0f} MB")
    del rows
    base = rss_mb()

    # ---------------- 建 FTS5 ----------------
    t = time.perf_counter()
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(text, tokenize='trigram')")
    if db.execute("SELECT COUNT(*) FROM mem_fts").fetchone()[0] == 0:
        db.execute("INSERT INTO mem_fts(rowid, text) SELECT id, text FROM memories")
        db.commit()
    print(f"\n（建 FTS5 trigram 索引：{time.perf_counter()-t:.1f}s）\n")

    # ---------------- B. 两阶段 ----------------
    for limit in (500, 2000, 5000):
        t = time.perf_counter()
        # trigram 最短 3 字，所以用 3-gram 滑窗做 OR 查询
        grams = [QUERY[i:i + 3] for i in range(len(QUERY) - 2)]
        match_expr = " OR ".join(f'"{g}"' for g in grams)
        ids = [r[0] for r in db.execute(
            "SELECT rowid FROM mem_fts WHERE mem_fts MATCH ? ORDER BY rank LIMIT ?",
            (match_expr, limit)).fetchall()]
        marks = ",".join("?" for _ in ids)
        rows = db.execute(f"""SELECT id, scope, text, vector, created, ended, user_id,
                                     fact_type, category, target_id, target_name
                              FROM memories WHERE id IN ({marks})""", ids).fetchall() if ids else []
        t_fetch = time.perf_counter() - t
        t = time.perf_counter()
        if rows:
            pipeline(rows, q_vec, q_tokens)
        t_calc = time.perf_counter() - t
        print(f"B 两阶段（预筛 {limit:>5}）  拉取 {t_fetch:5.2f}s + 计算 {t_calc:5.2f}s"
              f" = {t_fetch+t_calc:5.2f}s   候选 {len(rows):>5} 条")
        del rows

    # ---------------- C. 矩阵缓存 ----------------
    print()
    t = time.perf_counter()
    all_vecs = db.execute("SELECT vector FROM memories WHERE vector IS NOT NULL").fetchall()
    mat = np.vstack([np.frombuffer(v[0], dtype=np.float32) for v in all_vecs])
    t_build = time.perf_counter() - t
    t = time.perf_counter()
    for _ in range(20):
        sims = mat @ q_vec
    t_query = (time.perf_counter() - t) / 20
    order = np.argsort(-sims)[:4]
    print(f"C 矩阵缓存（常驻）      建矩阵 {t_build:5.1f}s（一次性）"
          f"  单次查询 {t_query*1000:5.1f} ms   矩阵 {mat.nbytes/1024/1024:5.0f} MB")
    print(f"   外推到 700k：矩阵 {700_000*DIM*4/1024**3:.1f} GB，单次查询 "
          f"{t_query*7*1000:.0f} ms")

    db.close()


if __name__ == "__main__":
    main()
