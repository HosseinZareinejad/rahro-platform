# BGE cross-encoder comparison (phase 2 supplement)

This run evaluates the `BAAI/bge-reranker-v2-m3` cross-encoder (int8 ONNX, pinned in [the model lock](../../../data/model-lock.json)) with the same procedure, corpus, splits and selection rule as the original phase 2 run. The original E5 lock and holdout record are unchanged. Command:

```powershell
python -m scripts.rag dev --reranker bge --without-second-encoder --output results/phase2/bge/dev
python -m scripts.rag test --lock results/phase2/bge/dev/selection.json --output results/phase2/bge/test
python -m scripts.rag answers --lock results/phase2/bge/dev/selection.json --output results/phase2/bge/answers --generation extractive
```

Setup: i7-13620H, Windows 11, Qdrant 1.16.3 in Docker, ONNX Runtime 1.31.1 with four CPU threads, sequential queries. The kind cluster from phase 6 was idle in the background during these runs.

## Development (selection)

The rule was fixed before the run: select by Recall@5, then MRR@10, then the smaller weight. The dense stage and BM25 + RRF stage (A, B, D) reproduce the original run. E rows rerank the same 16-candidate D shortlist with BGE.

| Run | Recall@5 | MRR@10 | p95 |
|---|---:|---:|---:|
| D, hybrid without reranking | 91.67% | 0.863 | 10.29 ms |
| E, pure BGE order | 95.24% | 0.929 | 1,334 ms |
| E20, rank blend 0.20 | 95.24% | 0.864 | 1,372 ms |
| E35 | 97.62% | 0.906 | 1,296 ms |
| **E60, selected** | **97.62%** | **0.925** | 1,286 ms |
| Original E5 selection (E20, e5 token reranking) | 91.67% | 0.874 | 135 ms |

The dev evidence threshold for BGE scores is −5.665. At that threshold, 88.1% of answerable dev questions have correct first evidence, versus 66.7% for the E5 lock. Both reject 8/8 unanswerable dev questions. [Dev metrics](dev/metrics.json) · [Selection](dev/selection.json)

## Held-out (run once, after selection)

| Configuration | Recall@5 | MRR@10 | p95 |
|---|---:|---:|---:|
| A, fixed + E5 dense | 91.67% | 0.828 | 9.56 ms |
| BGE lock (E60) | **95.24%** | **0.897** | 1,226 ms |
| Original E5 lock (from the phase 2 report) | 90.48% | 0.823 | 127 ms |

The paired change against A is +3.57 pp Recall@5, with a 95% grouped bootstrap interval of [0.00, +8.14] pp over 11 fact families. The interval touches zero. [Test metrics](test/metrics.json)

Extractive answers with the BGE lock, graded automatically against the same gold labels:

| | BGE lock | E5 lock |
|---|---:|---:|
| Correct / partial / incorrect (50) | **34 / 5 / 11** | 30 / 5 / 15 |
| Citations matching gold facts | 35 / 40 | 30 / 34 |
| False abstentions on answerable (42) | 6 | 11 |
| Correct abstentions on unanswerable (8) | 4 | 5 |
| Answer p95 | 1,186 ms | 126 ms |

[Answer metrics](answers/metrics.json) · [Raw answers](answers/answers.jsonl) · [Review sheet](answers/review.csv)

## Decision

BGE improves held-out retrieval and answers and reduces false abstentions. It also rejects one fewer unanswerable question and adds about 1.1 s per query on this CPU. The served profile stays the E5 lock so that the latency-bound measurements in phases 3–6 remain valid. The BGE lock is the quality profile for hardware with more inference headroom. To serve it, set `RAG_SERVING_CONFIG=data/serving.bge.json` (the serving block of the BGE lock) and rerun the agent evaluation.
