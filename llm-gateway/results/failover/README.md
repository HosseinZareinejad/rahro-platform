# Failover between two real inference servers

Phase 4 showed failover between deterministic mocks. This drill runs the same gateway in front of two real llama.cpp servers. Each runs Qwen2.5-1.5B-Instruct Q4_K_M on the CPU (pinned image `b13449`, 4 threads, 2 slots, 2.5 GiB limit). Both servers do real inference. They are two independent processes of the same engine and model, not two vendors. No external API provider was used.

```powershell
docker compose -p rahro-failover -f deploy/compose.failover.yaml up --build --wait
python loadtest/failover_drill.py --out results/failover/<run>
```

Two client workers send Persian chat requests continuously for 120 s (`max_tokens` 24, temperature 0). At 25 s the drill sends SIGKILL to provider A. At 70 s it starts A again. Afterwards it opens a stream on A and kills A after the fifth content chunk. Breaker: 3 consecutive failures, 15 s open. Config: [gateway.failover.json](../../deploy/gateway.failover.json).

## Results

| | Run 1: default dialer | Run 2: `connect_timeout` 1 s |
|---|---:|---:|
| Requests / succeeded | 246 / 246 | **271 / 271** |
| Sent while A was down, all served by B | 109 / 109 | 104 / 104 |
| Requests in flight on A at the kill, completed on B | 2 / 2 | 2 / 2 |
| Latency p50 / p95, all requests | 0.88 / 0.98 s | 0.88 / 0.95 s |
| Slowest request | 9.09 s | **1.88 s** |
| Half-open probe while A was still down | 8.8 s request | 1.84 s request |
| Back on A after A was healthy | 5.3 s | 2.2 s |
| Stream cut after commit: provider switched? | no, closed without `[DONE]` | no, closed without `[DONE]` |

Raw data: [run 1](run1-default-dialer/report.json) · [run 1 requests](run1-default-dialer/requests.jsonl) · [run 2](run2-connect-timeout/report.json) · [run 2 requests](run2-connect-timeout/requests.jsonl)

## What the first run found

No request failed in run 1. The slowest requests took 9 s, though. The gateway logs showed each first attempt to the removed container failing with `connection_error` after about 8 s. The gateway used Go's default dialer, which allows 30 s for DNS resolution and TCP connect. Resolving a container name that no longer exists took about 8 s in Docker's embedded DNS. The same delay hit the breaker's half-open probe while A was still down.

The fix adds `connect_timeout` (default 5 s, at most 30 s). It wraps the upstream dialer, so DNS resolution and TCP connect for one attempt share one bound. The provider's response timeout is separate and unchanged. `TestConnectTimeoutFailsOverQuickly` uses a dialer that never resolves and checks that the request falls back within the bound. Run 2 used 1 s.

## Behaviors verified

- **Non-streaming requests survive a mid-request kill.** A non-streaming response is committed only after the upstream body is complete. A request cut off on A therefore retries on B (2 of 2 in each run).
- **A committed stream is never switched.** The client had already received A's first tokens. The gateway closed the stream without a success marker, and B was not called. This matches the rule that a partial answer from one model is never spliced with another.
- **Breaker cycle on real failures.** In run 2 A's circuit opened 3 times and was probed 3 times (half-open). It closed after the first probe that succeeded once A was back. Metrics deltas: 106 `circuit_open` skips and 6 `connection_error` attempts on A, and 112 fallbacks to B.
