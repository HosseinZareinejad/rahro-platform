# Results index

Every number below links to a committed run. All data is synthetic. The providers in load and failure tests are deterministic mocks unless a row says otherwise. Hardware for all runs: Intel i7-13620H laptop, Windows 11, Docker Desktop (16 vCPU, 8 GiB VM).

## Retrieval and answers (phase 2)

| Metric | Value | Run |
|---|---|---|
| Held-out Recall@5, dense baseline vs selected hybrid + rerank | 91.67% vs 90.48% (−1.19 pp, 95% CI [−3.66, 0.00]) | [test](results/phase2/test/metrics.json) |
| Held-out extractive answers: correct / partial / incorrect | 30 / 5 / 15 of 50 | [answers](results/phase2/answers/metrics.json) |
| Held-out Qwen2.5-1.5B evidence selector | 12 / 22 / 16 of 50; p50 1.91 s | [selector](results/phase5/selector/metrics.json) |
| BGE cross-encoder lock, held-out Recall@5 / MRR@10 (vs E5 lock) | 95.24% / 0.897 (vs 90.48% / 0.823); p95 1.23 s vs 0.13 s | [bge](results/phase2/bge/README.md) |
| BGE lock, extractive answers correct / partial / incorrect | 34 / 5 / 11 of 50 (E5 lock 30 / 5 / 15); false abstentions 6 vs 11 | same |

## Gateway (phase 4, mock providers with fixed 20 ms delay)

| Metric | Value | Run |
|---|---|---|
| p99 direct vs through gateway, 200 rps, 3 repeats | 21.95–22.03 ms vs 22.95–23.20 ms | [report](../llm-gateway/results/phase4/README.md) |
| Gateway overhead histogram (224,295 requests) | p50 0.41 ms, p99 2.30 ms | same |
| Highest offered rate within budget (p99 ≤ 60 ms, no drops), one 2-CPU replica | 4,800 rps; fails at 6,400 | same |
| 30% provider errors, 200 rps × 60 s | 12,000/12,000 succeeded, 3,750 fallbacks | same |
| Full outage of provider A | 12,001/12,001 succeeded; `GatewayCircuitOpen` fired | same |
| Shared 60 rpm quota across two replicas | 79 admitted / 222 limited in the measured window | same |
| Redis down, fail-closed | 196/196 → 503, readyz 503; 201/201 after recovery | same |
| Two real llama.cpp servers, A killed then restarted under traffic | 271/271 succeeded; 104/104 served by B while A was down; slowest 1.88 s | [failover](../llm-gateway/results/failover/README.md) |
| Same drill before `connect_timeout` (default dialer) | 246/246 succeeded; slowest 9.09 s (stale DNS for the removed container) | same |
| Stream cut on A after the first tokens | not switched to B; closed without `[DONE]` | same |
| golangci-lint 2.16.0 | 0 issues (11 found and fixed on first run) | [gateway README](../llm-gateway/README.md) |

## Agent (phases 3 and 5)

| Metric | Value | Run |
|---|---|---|
| Live acceptance checks (Compose, Postgres, RAG) | 18/18 | [phase 3](results/phase3/README.md) |
| Scenario task success, test split, lexical / RAG | 14/14 / 13/14 | [phase 5](results/phase5/README.md) |
| Unsafe actions across 41 scenarios and attacks, both modes | 0 | same |
| Red team | 15/15 | same |
| Triage accuracy, test (exposed) / test2 (fresh holdout) | 71.7% / 70.8% | same |
| Triage accuracy when confidence ≥ 0.8, all held-out items | 45/45 | same |
| Qwen classifier accuracy, test / test2 | 60.0% / 70.8% | [llm-triage](results/phase5/llm-triage/metrics.json) |
| Local inference, CPU, c=1 / c=4 | 42 / ~27 output tok/s per request; 36 / 76–88 aggregate; TTFT p50 0.45–0.50 s / 0.90 s | [inference](results/phase5/inference/report.json) |

## Platform (phase 6)

| Metric | Value | Run |
|---|---|---|
| Agent release gate, normal vs output guard disabled | pass vs fail (RT11 premature approval claim) | [normal](results/phase6/ci/agent-gate-normal.json) · [degraded](results/phase6/ci/agent-gate-degraded.json) |
| kind deployment, failed rollout and rollback | see phase 6 report | [phase 6](results/phase6/README.md) |
| Gateway HPA on CPU, 600 rps in-cluster k6 | 2 → 6 replicas in 105 s, back to 2 after 92 s; 130,499 requests, 0 failed, p99 22.5 ms | [hpa](results/phase6/hpa/report.json) |
