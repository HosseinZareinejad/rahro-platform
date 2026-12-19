# Phase 4: gateway under load, failure and quota

Recorded on 2026-12-19 with `loadtest/run_phase4.py` against `deploy/compose.yaml` (project `rahro-gw`). [Raw report](report.json) · [k6 summaries](raw/)

**Setup.** Intel i7-13620H laptop, Windows 11, Docker Desktop 27.3.1 (VM: 16 CPUs, 8 GiB). Each gateway replica is limited to 2 CPUs and 256 MiB. Redis 7.4 holds quotas and the ledger. Both mock providers answer after a fixed 20 ms delay, and streams send three chunks 20 ms apart. k6 1.2.0, the gateways, the mocks, Redis and Prometheus all run on the same machine, so these numbers compare paths. They are not a capacity claim. Each run has a 10 s warmup and then a 30 s constant-arrival-rate window, which is the only part reported. Payload: one Persian user message, `max_tokens: 64`, `temperature: 0`, non-streaming unless stated. The cache is enabled only for the `support-faq` alias, which the load test does not use. Source: `llm-gateway` at `f58a827` plus the uncommitted phase 4 changes.

**Budget, declared before the runs:** p99 ≤ 60 ms, failure rate < 0.1% and zero dropped iterations in the measured window.

## Direct vs through the gateway, 200 rps, three repeats

| Path | p50 (ms) | p99 per run (ms) | Requests | Failures |
|---|---|---|---:|---:|
| Direct to mock | 20.85 · 20.88 · 20.85 | 22.03 · 21.97 · 21.95 | 3 × 6,001 | 0 |
| Through gateway | 21.74 · 21.71 · 21.72 | 23.20 · 22.95 · 23.04 | 3 × 6,001 | 0 |

The gateway added about 0.9 ms at the median and about 1.1 ms at p99. Comparing two p99 values compares two distributions. The per-request view comes from the gateway's own `rahro_gateway_overhead_seconds` histogram (receipt to response written, minus the upstream round trip from request sent to body read, single-attempt JSON only). Over all 224,295 such requests in the session: **p50 0.41 ms, p90 0.85 ms, p99 2.30 ms** (bucket interpolation, includes the high-rate steps).

## Highest sustained rate within budget

| Offered rps | Direct p99 | Gateway p99 | Gateway dropped iterations | Within budget (gateway) |
|---:|---:|---:|---:|---|
| 400 | 21.50 | 22.74 | 0 | yes |
| 800 (first run) | 21.43 | 22.91 | 12 | **no** |
| 800 (repeat) | 21.48 | 22.28 | 0 | yes |
| 1,600 | 21.66 | 23.49 | 0 | yes |
| 2,400 | 22.24 | 24.06 | 0 | yes |
| 3,200 | 21.93 | 27.94 | 0 | yes |
| 4,800 | 23.11 | 33.98 | 0 | yes |
| 6,400 | 24.16 | 40.51 | 201 | no |
| 8,000 | 25.01 | 75.45 | 0 | no |

**One 2-CPU gateway replica sustained 4,800 rps within the budget. It failed the budget at 6,400 rps (dropped iterations) and at 8,000 rps (p99 75 ms).** Direct calls stayed within budget up to 8,000 rps. No request failed in any step. The first 800 rps run dropped 12 iterations and its repeat dropped none. That is an unexplained transient, probably host scheduling, and both runs are kept.

## Streaming, 100 rps

| Path | Time to first byte p50 / p99 (ms) | Full stream p99 (ms) | Requests | Failures |
|---|---|---|---:|---:|
| Direct | 20.94 / 22.05 | 64.20 | 3,001 | 0 |
| Gateway | 21.53 / 23.23 | 65.75 | 3,001 | 0 |

The gateway asks providers for `stream_options.include_usage` and records the final usage chunk.

## Failures

- **30% errors on provider A, 200 rps for 60 s.** The mock failed exactly 3 of every 10 requests, spread evenly. **All 12,000 requests succeeded.** Across warmup and measurement, the gateway recorded 3,750 fallbacks to provider B, the same as the 3,750 injected errors. p50 was 21.96 ms and p90 and p99 were 42.88 ms and 43.79 ms, because a failed attempt costs one more 20 ms upstream call. The breaker never opened, since errors were never consecutive. [ADR-0001](../../docs/decisions/ADR-0001-circuit-breaker.md)
- **Full outage of provider A, 100 rps for 120 s.** At t = 25 s provider A returned 503 for every request; at t = 85 s it recovered. **All 12,001 requests succeeded** (p99 24.66 ms). After five consecutive failures the replica's circuit opened and requests skipped provider A. The Prometheus alert `GatewayCircuitOpen` went pending, then **firing**, then cleared after the half-open probe succeeded. The timeline is in `report.json → outage.timeline`.
- **Redis stopped (fail-closed).** 196 of 196 requests got 503 `quota_unavailable` and `/readyz` returned 503. After Redis restarted, 201 of 201 succeeded.

## Quota shared by two replicas

Tenant `quota-demo` has 60 requests per minute. k6 alternated requests between `gateway` and `gateway-2` at 10 rps: a 1 s warmup, then 30 s measured. In the measured window **79 of 301 requests were admitted and 222 got 429** with `Retry-After`. Capacity 60 plus refill of 1 per second gives about 90 admissions across warmup and measurement, and the warmup took part of the bucket. The unit test `TestQuotaIsSharedAcrossReplicas` checks the exact count: 5 admitted of 12 concurrent requests across two replicas.

## Tests

`go test -race -count=3 ./...` passes in the `golang:1.26-alpine` toolchain with gcc. New tests cover the breaker state machine, skipping and probing an open circuit, all circuits open (503 with `Retry-After`), same-provider retry with `Retry-After`, RPM refill, TPM reservation and reconciliation, refund on failure, a request larger than the quota, quota shared across replicas, Redis outage in both `on_error` modes, cache eligibility, tenant and KB isolation, cost and ledger math including unknown prices and unknown stream usage, aliases, key scoping and capability skips.

## Not done

- **No second real provider.** No provider credentials were available, so failover is shown between two deterministic mocks only. Phase 5 puts a real local model (llama.cpp) behind the gateway.
- `golangci-lint` was not run. `gofmt` and `go vet` are clean.
- The pricing entry is a labeled synthetic fixture for ledger math, not a provider price.
