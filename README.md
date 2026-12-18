# Rahro Persian Support API

Rahro is a fictional ride-hailing support platform. The Persian RAG path searches Markdown policies in Qdrant, combines dense and BM25 retrieval with RRF, and reranks the shortlist. It returns source text with versioned citations. A separate local LLM mode chooses relevant evidence through the Go gateway.

See the [RAG quickstart and evaluation procedure](docs/phase2.md). The commands below run the phase 1 fixture and transport demo.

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
