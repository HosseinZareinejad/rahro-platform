# Rahro LLM Gateway

An OpenAI-compatible chat-completions gateway in Go for the Rahro support platform. Each model alias maps to an ordered provider chain. The gateway relays JSON and SSE, fails over before the response is committed, opens a circuit breaker on failing providers, enforces per-tenant request and token quotas in Redis, caches explicitly public FAQ answers, and records token usage and cost. The companion `support-rag` repository runs it in front of the support agent.

[Phase 4 load, failure and quota results](results/phase4/README.md) · [Failover between two real llama.cpp servers](results/failover/README.md) · [Design decisions](docs/decisions/)

## Endpoints

| Route | Behavior |
|---|---|
| `GET /healthz` | Process is up |
| `GET /readyz` | Configuration loaded. With quotas failing closed, also Redis reachable |
| `GET /metrics` | Prometheus metrics |
| `GET /v1/models` | Aliases this key may use, bearer key required |
| `POST /v1/chat/completions` | Authenticated JSON proxy or SSE relay |

Response headers: `X-Request-ID` (propagated or created), `X-Gateway-Provider` (the committed attempt), `X-Cache: HIT|MISS|BYPASS` when the cache is configured, and `X-Gateway-Cost-USD` on JSON responses (`unknown` when usage or price is missing). A rejected quota check returns 429 with `Retry-After`.

## Configuration

`GATEWAY_CONFIG` points at a JSON file ([example](deploy/gateway.json)). The phase 1 single-alias format (`alias`, `key_env`, `providers[].model`) still loads.

| Section | Meaning |
|---|---|
| `request_timeout`, `connect_timeout` | Whole-request deadline across the chain; DNS plus TCP connect bound per attempt (default 5 s), so a vanished host fails over quickly |
| `providers` | Name, base URL, per-attempt timeout, optional `token_env` and `capabilities` (`stream`, `json_schema`, `tools`, `stream_usage`). Incompatible providers are skipped for a request. |
| `models` | Alias → chain of `{provider, model}`, tried in order |
| `keys` | `key_env`, `tenant`, `rpm`, `tpm`, `allowed_models`, `allow_cache` |
| `pricing` | `provider/model` → USD per million input and output tokens, with `source` and `as_of`. Missing entries are reported as unknown cost, never zero |
| `breaker` | `failures` (consecutive) and `open_for` |
| `retry` | `attempts_per_provider` (1–3), `max_attempts`, `backoff`, `max_backoff` |
| `cache` | `enabled`, `ttl`, allowlisted `models` |
| `redis` | `addr_env`, `on_error` (`deny` or `allow`), `key_prefix` |

## Request path

1. Authenticate the bearer key (constant-time over all keys) and check the alias is allowed for that key.
2. Reserve quota: one request and an estimated token count (prompt bytes / 4 + `max_tokens`) in two Redis token buckets, atomically in Lua. Over quota → 429 with `Retry-After`. [ADR-0002](docs/decisions/ADR-0002-redis-token-buckets.md)
3. Serve a cache hit if the request is eligible: an allowlisted alias, `temperature: 0`, not streaming, no tools, and the caller marks it `X-Gateway-Cache: public`. [ADR-0003](docs/decisions/ADR-0003-response-cache-policy.md)
4. Walk the chain within one overall deadline. Skip open circuits and incompatible providers, and retry the same provider with jittered backoff if configured. Connection errors, 408, 429, 5xx and invalid responses move on. Other 4xx responses stop with a sanitized error. [ADR-0001](docs/decisions/ADR-0001-circuit-breaker.md)
5. For SSE, wait for the first valid data frame, then commit, relay each complete frame and flush. After commitment there is no second provider. A broken stream ends without a synthetic `[DONE]`. Client disconnects cancel the upstream request.
6. Reconcile the token reservation with reported usage. Write usage, cost, unknown counts and cache hits to the tenant's daily Redis ledger, then update metrics.

Limits: 64 KiB requests, 1 MiB JSON responses, 256 KiB SSE frames, no upstream redirects. Logs include request ID, tenant, provider, outcome, status and timing, never headers, prompts or completions.

## Metrics

`rahro_gateway_` + `requests_total`, `request_duration_seconds`, `ttft_seconds`, `overhead_seconds`, `upstream_attempts_total{provider,outcome}`, `upstream_duration_seconds`, `fallbacks_total`, `circuit_state`, `circuit_transitions_total`, `ratelimit_rejections_total`, `ratelimit_errors_total`, `cache_requests_total`, `tokens_total`, `cost_usd_total`, `usage_unknown_total`, `inflight_requests`. Labels come only from configuration and fixed code paths. The [Grafana dashboard](deploy/grafana/dashboards/gateway.json) and [alert rules](deploy/prometheus/alerts.yml) are provisioned by the deploy profile.

## Run

```powershell
docker compose -p rahro-gw -f deploy/compose.yaml up --build --wait
```

This starts Redis, two mock providers (`127.0.0.1:8081`, `:8082`), two gateway replicas (`:8080`, `:8090`), Prometheus (`:9090`) and Grafana (`:3000`, anonymous viewer). Demo keys: `rahro-local-gateway`, `rahro-local-loadtest`, `rahro-local-quota-demo` (60 rpm).

```powershell
curl.exe -s http://127.0.0.1:8080/v1/chat/completions -H 'Authorization: Bearer rahro-local-gateway' -H 'Content-Type: application/json' -d '{\"model\":\"support-default\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}'
```

The mocks accept `POST /control` with `{"mode":"ok|fail|rate_limit|timeout|cut|...","delay_ms":20,"chunk_delay_ms":20,"error_rate":0.3}` for failure drills. Reproduce the recorded series with `python loadtest/run_phase4.py --out results/local/phase4` (k6 runs in the pinned `grafana/k6:1.2.0` image).

`deploy/compose.failover.yaml` puts the gateway in front of two llama.cpp servers running the local Qwen GGUF. `python loadtest/failover_drill.py --out results/local/failover` kills and restarts provider A under traffic and cuts a committed stream ([results](results/failover/README.md)).

## Checks

```text
go fmt ./...
go vet ./...
golangci-lint run ./...
go test -race -count=3 -timeout 300s ./...
```

golangci-lint 2.16.0 (default linters: errcheck, govet, ineffassign, staticcheck, unused) reports 0 issues. Its first run found 11, all fixed: unchecked `Body.Close` errors, numeric HTTP status literals, raw zero-width non-joiners in string literals, a duplicated boolean expression in a test and an unused method. Without a local install: `docker run --rm -v ${PWD}:/app -w /app golangci/golangci-lint:v2.16.0 golangci-lint run ./...`.

The race detector needs CGO and a C toolchain. Without a local Go install, use `docker run --rm -v ${PWD}:/src -w /src golang:1.26-alpine sh -c "apk add build-base && CGO_ENABLED=1 go test -race ./..."`.
