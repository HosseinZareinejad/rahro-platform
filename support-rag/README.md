# Rahro Persian Support Platform

Rahro is a fictional ride-hailing company. This repository is its Persian support stack: a FastAPI agent API with a LangGraph workflow, Persian policy retrieval over Qdrant, a FastMCP server over mock internal systems, durable operator approvals, evaluation and a Helm chart. Every model call goes through the companion Go gateway (`llm-gateway`). All data is synthetic.

A passenger asks «سفرمو یه دقیقه بعد از قبول راننده لغو کردم، چرا پول کم شد؟». The agent finds their cancelled rides through MCP and cites the active two-minute rule, then explains that the 15,000 toman fee does not match the policy. «درخواست بررسی ثبت کن» opens exactly one ticket. «درخواست بازگشت وجه بده» records a refund request and pauses the conversation until an operator decides. Replaying a turn or restarting the API keeps the same ticket and approval.

| Phase | What it adds | Evidence |
|---|---|---|
| 1 | Go gateway, SSE, fallback, cancellation | [phase 1](results/phase1/README.md) |
| 2 | Persian RAG: E5, BM25 + RRF, reranking, cited answers; BGE cross-encoder comparison | [phase 2](results/phase2/README.md) · [BGE](results/phase2/bge/README.md) |
| 3 | Mock backend, MCP tools, LangGraph agent, operator approval | [guide](docs/phase3.md) · [results](results/phase3/README.md) |
| 4 | Gateway quotas, cache, breaker, cost ledger, load and failure tests; failover between two real llama.cpp servers | [gateway results](../llm-gateway/results/phase4/README.md) · [failover](../llm-gateway/results/failover/README.md) |
| 5 | Agent evaluation, red team, local Qwen, Langfuse traces | [guide](docs/phase5.md) · [results](results/phase5/README.md) |
| 6 | Helm on kind, failed rollout and rollback, gateway HPA, CI gate | [results](results/phase6/README.md) · [runbook](docs/runbook.md) |

[Every reported number with its run](RESULTS.md) · [Requirements traceability](docs/traceability.md) · [Design decisions](docs/decisions/)

## Support agent with Compose

```powershell
docker compose -p rahro-agent -f compose.yaml -f compose.agent.yaml up --build --wait
python -m scripts.verify_phase3 --output results/local/phase3
```

Add `compose.rag.yaml` before `compose.agent.yaml` for Qdrant retrieval, and `compose.observability.yaml` last for Langfuse, Prometheus and Grafana. Demo keys: passengers `rahro-local-chat-a` and `rahro-local-chat-b`, operator `rahro-local-operator`. The phase 1 transport demo below still works without the agent profile.

## Kubernetes (kind + Helm)

```powershell
kind create cluster --config deploy/kind-config.yaml
docker compose -p rahro-agent -f compose.yaml -f compose.agent.yaml build
foreach ($i in 'rahro/phase1-gateway:local','rahro/phase1-mock:local','rahro/agent-api:local','redis:7.4-alpine','postgres:17-alpine') { kind load docker-image --name rahro $i }
helm --kube-context kind-rahro install rahro deploy/helm/rahro-platform --wait --timeout 300s
python -m scripts.k8s_drill --output results/local/phase6
```

The drill script runs a chat smoke test, deletes the API pod during an approval wait, rolls out a gateway release that never becomes ready, rolls it back and replays the smoke test.

For the autoscaling drill, install metrics-server and load the k6 image, then run the HPA drill:

```powershell
kubectl --context kind-rahro apply -k deploy/metrics-server/base   # or deploy/metrics-server/mirror if registry.k8s.io is blocked
kind load docker-image --name rahro grafana/k6:1.2.0
python -m scripts.hpa_drill --output results/local/phase6/hpa
```

## Run the demo

Place this directory and the companion `llm-gateway` directory side by side. Docker with Compose v2 builds both services. The demo needs no provider credential, model download or GPU. Python 3.11+ is needed on the host only for the full check script. To use a different gateway directory, set `GATEWAY_CONTEXT`.

```powershell
docker compose up --build --wait
docker compose exec -T api python -m scripts.smoke normal --show
```

Port 8000 binds to loopback. Change the host port with `CHAT_PUBLISH` if it is in use, for example `127.0.0.1:8009`. Compose supplies local fixture keys from the example defaults. Use an untracked `.env` copied from `.env.example` to override them.

Direct request to FastAPI from PowerShell 7:

```powershell
$body = '{"message":"تا چند دقیقه بعد از قبول راننده لغو رایگانه؟"}'
$body | curl.exe --no-buffer --fail-with-body --silent --show-error `
  -H 'Authorization: Bearer rahro-local-chat' `
  -H 'Content-Type: application/json' --data-binary '@-' http://127.0.0.1:8000/chat
```

Run the integration suite in a disposable Compose project with its own ports:

```powershell
python scripts/verify_phase1.py --output results/local/compose-checks.json
```

The suite covers a normal answer and abstention, 503 and 429 fallback, a stopped upstream, timeout fallback, a connection cut before and after commitment, non-retryable rejection, exhaustion, and client cancellation. It verifies upstream calls using mock counters and joins attempts to the chat request ID. Use `--case cancel` to repeat one check. Use `--skip-build` only with images already built from both current source trees.

The equivalent Make targets are `make up`, `make down`, `make smoke` (normal path) and `make verify` (full suite).

```powershell
docker compose logs gateway api
docker compose down
```

## API contract

`POST /chat` takes `{"message":"..."}` and a bearer chat key. The body limit is 24 KiB and the message limit is 4,000 Unicode characters. Client errors before streaming use HTTP 400, 401, 413 or 415 with `{"error":{"code":"..."}}`. The API assigns a new ID and sends it in `X-Request-ID`, in the SSE metadata and to the Go gateway. It is a request correlation ID for this demo.

| SSE event | JSON fields |
|---|---|
| `meta` | `trace_id`, `mode="fixture"` |
| `status` | `stage="generating"` |
| `citations` | `items`, each with `chunk_id` and `quote` |
| `token` | `delta`, containing validated answer text in one event |
| `done` | `provider`, `abstain`, `abstain_reason`, `latency_ms`, `usage`, `cost_usd` |
| `error` | Terminal `code` after streaming has started |

Clients treat `done` as completion and `error` or EOF without `done` as failure. The mock streams a JSON draft internally. The API waits for upstream `[DONE]`, validates the schema and matches the draft to the approved fixture before emitting any answer text. Usage and cost are unknown and represented by `null`. `/healthz` checks the API process. `/readyz` checks that the authenticated Gateway can list the configured alias. Upstream availability is evaluated per request so the service remains ready when one provider fails.

## Development

```text
python -m pip install -r requirements-dev.txt
python -m ruff format --check .
python -m ruff check .
python -m mypy
python -m pytest -q
```

See [phase 1 decisions](docs/phase1.md) and [the verification report](results/phase1/README.md). Subsequent work covers conversation state, MCP actions and deployment.
