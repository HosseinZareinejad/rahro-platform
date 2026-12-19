# Phase 2 evaluation

The measured configuration uses multilingual E5-small Q8 ONNX embeddings, Qdrant 1.16.3, BM25 and RRF, then E5 token-level reranking with a 0.20 rank weight. The synthetic corpus has 38 Markdown versions, including six superseded versions. The selected index contains 70 chunks. The two splits each contain 50 questions, including 42 answerable questions. Policy fact groups are disjoint between splits. The lock includes the original-text span labels, corpus and dataset hashes, selected configuration and model revision. [Dev lock](dev/selection.json) · [Index and retrieval evidence](test/metrics.json)

The benchmark ran on an Intel i7-13620H, with Qdrant in Docker and ONNX Runtime 1.31.1 using four CPU threads on Windows. Requests ran sequentially after warmup. Latencies below are retrieval latencies for this setup.

## Development

| Run | Retrieval setup | Recall@5 | MRR@10 | p95 |
|---|---|---:|---:|---:|
| A | Fixed + E5 dense | 88.10% | 0.793 | 10.79 ms |
| B | Heading-aware + E5 dense | 80.95% | 0.738 | 10.69 ms |
| D | A + BM25 and RRF | 91.67% | 0.887 | 12.38 ms |
| E | D + pure E5 token reranking | 85.71% | 0.815 | 126.65 ms |
| E20 | D + reranking, weight 0.20 | 91.67% | 0.874 | 135.30 ms |
| E35 | D + reranking, weight 0.35 | 91.67% | 0.872 | 122.95 ms |
| E60 | D + reranking, weight 0.60 | 88.10% | 0.836 | 133.95 ms |

E20 had the highest MRR among reranking runs tied for maximum Recall@5. The dev evidence threshold is 0.802327. The benchmark includes the latency cost of reranking and preserves the faster D result. BGE and the real Qwen selector still require their complete weight downloads for evaluation. [Dev metrics and slices](dev/metrics.json)

A supplemental dev-only comparison held heading-aware chunks fixed. E5 reached 80.95% Recall@5 and 0.738 MRR@10. MiniLM reached 82.14% Recall@5 and 0.611 MRR@10. Both used the same XLM-R tokenizer, verified against the shared SentencePiece model on all 152 distinct passages and dev queries in the check. The supplemental run left the previously locked configuration and holdout untouched. [Encoder comparison](encoders/metrics.json) · [Tokenizer equivalence](encoders/tokenizer-equivalence.json)

## Held-out retrieval

| Configuration | Recall@5 | Recall@10 | MRR@10 | p95 |
|---|---:|---:|---:|---:|
| A, fixed + E5 dense | 91.67% | 95.24% | 0.828 | 10.21 ms |
| Selected hybrid + E20 | 90.48% | 95.24% | 0.823 | 127.48 ms |

The paired change in Recall@5 is −1.19 percentage points. The 95% grouped bootstrap interval is [−3.66, 0.00] pp over 11 connected fact families. The test Finglish slice covered 1 of 3 items at rank five. Misses include the Finglish late-cancellation question T003, the colloquial refund withdrawal question T013, and the formal gift-credit withdrawal question T008. [Raw baseline hits](test/A.jsonl) · [Raw selected hits](test/E.jsonl) · [Aggregates and intervals](test/metrics.json)

## Held-out answers

The measured answer mode renders the highest-ranked validated policy quote when it clears the threshold. On the 50 synthetic cases, the automated check rated **30 correct, 5 partial, and 15 incorrect**. It counted **34/34 exact source quotes** and **30/34 citations matching the gold facts**. The system abstained on **5/8 unanswerable cases** and on **11/42 answerable cases**. All five multi-hop answers were partial in extractive mode. End-to-end answer p95 was **126.00 ms** in the evaluation process.

Exact quote support and answer relevance are separate metrics. The question and policy labels were authored for this project, and the reported grades use those labels. A CSV is available for independent human grading. [Answer report](answers/metrics.json) · [Raw answers](answers/answers.jsonl) · [Human review sheet](answers/review.csv)

## System checks

- **29 pytest cases passed**, including tests on the running Qdrant, CPU inference service and API. Re-ingestion reused the same snapshot. A QA alias switched from the old policy to a new version while removing a deleted document. Passenger queries excluded driver-only and superseded policy data. [Test output](live-pytest.txt) · [Replay report](replay-index.json)
- The HTTP API returned a versioned Persian citation, then abstained on a known out-of-scope fixture. It produced a terminal error with no cited answer when Qdrant was stopped and when the model endpoint was unreachable. The answer recovered after Qdrant restarted. [Demo](demo.json) · [Qdrant outage](qdrant-outage.json) · [Model outage](model-outage.json) · [Recovery](recovered.json)
- The live Qdrant regression gate passed on frozen dev vectors and rejected a deliberately degraded candidate limit. [Normal gate](ci/normal.json) · [Degraded gate](ci/degraded.json)
- The RAG selector schema and streaming were verified through Go with deterministic providers. The first provider returned 503 and the backup delivered the selection under the same request ID. The earlier phase 1 transport checks also passed. [Selector trace](selector-transport.json) · [Phase 1 regression](phase1-regression.json)
