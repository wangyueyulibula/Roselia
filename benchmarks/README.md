# 检索压测

复现 [docs/architecture.md](../docs/architecture.md) 里关于 RAG 检索性能的数字。

脚本按「全表扫描 + 暴力向量比对 + BM25 混合打分」的典型实现逐步骤复现，
用于回答一个问题：

> 全表扫描 + 暴力向量比对的 RAG，在 10 万 / 70 万条记忆时还能用吗？

## 跑法

```bash
pip install numpy psutil
cd benchmarks

# 单次全链路压测，N 为记忆条数
python bench_rag.py 20000
python bench_rag.py 100000

# 三种召回方案对比（需要先跑过 bench_rag.py 100000 生成库）
python bench_rag_compare.py
```

临时库写在系统临时目录的 `roselia_rag_bench.db`，100k 条约 430MB，跑完可以删。

## 结论摘要

单次查询耗时（1024 维，不含 embedding API）：

| 记忆条数 | 现状：全表扫描 | 两阶段：FTS5 预筛 2000 | 矩阵缓存 |
|---:|---:|---:|---:|
| 20,000 | 0.84 s | — | — |
| 100,000 | 4.30 s | **0.07 s** | 11 ms |
| 700,000（外推） | **~30 s** | ~0.2 s | 78 ms |

内存：现状 100k 时 815MB、700k 时 3–5GB；两阶段恒定 ~40MB；矩阵缓存 700k 需 2.7GB 常驻。

瓶颈不在点积，在 `fetchall()` —— 100k 时占 2.4s / 4.3s（55%）。
