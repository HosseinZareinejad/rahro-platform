# Support agent, MCP tools and operator approval

```mermaid
flowchart LR
  U[Passenger] -->|POST /chat SSE + Idempotency-Key| API[FastAPI agent API]
  API --> G[LangGraph: input_guard → triage → action node → output_guard]
  G -->|in-process| R[Phase 2 retrieval: Qdrant + E5 rerank]
  G -->|MCP streamable HTTP, 120 s user token| M[FastMCP server]
  M -->|60 s delegation token, one scope| B[Mock backend]
  B --> PG[(Postgres: rides, charges, tickets, refunds, approvals, audit)]
  G -->|checkpoints| PG2[(Postgres: LangGraph threads)]
  G -->|handoff summary| GW[Go gateway]
  O[Operator] -->|POST /operator/approvals/id| API
```

## Run it

The profile layers on the phase 1 Compose file. Without `compose.rag.yaml`, policy answers use a small lexical lookup over the same KB (smoke profile, no model weights). With it, the agent uses the measured phase 2 retrieval path.

```powershell
docker compose -p rahro-agent -f compose.yaml -f compose.agent.yaml up --build --wait
```

With RAG (fetch the E5 artifacts once with `python -m scripts.fetch_models e5`):

```powershell
docker compose -p rahro-agent -f compose.yaml -f compose.rag.yaml -f compose.agent.yaml up --build --wait qdrant models
python -m scripts.rag ingest
docker compose -p rahro-agent -f compose.yaml -f compose.rag.yaml -f compose.agent.yaml up --build --wait
```

Record the acceptance cases against a fresh database. The script restarts the API during an approval and stops both mock providers once:

```powershell
python -m scripts.verify_phase3 --output results/local/phase3 --files compose.yaml,compose.rag.yaml,compose.agent.yaml
```

One turn by hand (PowerShell 7). Reuse `conversation_id` from the `meta` event for later turns, and use a new `Idempotency-Key` per logical turn:

```powershell
$body = '{"message":"سفرمو یه دقیقه بعد از قبول راننده لغو کردم، چرا پول کم شد؟"}'
$body | curl.exe --no-buffer -sS -H 'Authorization: Bearer rahro-local-chat-a' `
  -H "Idempotency-Key: $([guid]::NewGuid().ToString('N'))" `
  -H 'Content-Type: application/json' --data-binary '@-' http://127.0.0.1:8000/chat
```

Demo credentials (local only): passengers `rahro-local-chat-a` → `passenger-a`, `rahro-local-chat-b` → `passenger-b`, operator `rahro-local-operator`. Override them in an untracked `.env`.

## API in agent mode (`AGENT_ENABLED=1`)

| Route | Who | Behavior |
|---|---|---|
| `POST /chat` | passenger | Body `{conversation_id?, message}`, header `Idempotency-Key` (8–64 chars). Replays return the stored events with `Idempotent-Replayed: true`. A changed body under the same key returns 409. Another user's conversation returns 404. |
| `GET /conversations/{id}` | owner | Messages, `waiting_for_approval` or `idle`, approval and ticket references |
| `GET /operator/approvals` | operator | Pending approvals with ride, amount and policy version |
| `POST /operator/approvals/{id}` | operator | `{decision, ride_id, amount_toman, policy_version, note?}`. Resumes the paused thread once |
| `GET /operator/tickets`, `GET /operator/audit` | operator | Ticket queue and audit trail |
| `GET /metrics/agent` | — | Turn outcomes, tool calls, handoff reasons, guard failures, turn latency |

SSE events: `meta {conversation_id, trace_id, mode}`, `status {stage}`, `tool {name, status}`, `citations {items}`, `token {delta}` (validated text only), `handoff {ticket_id, reason, priority}`, `approval {approval_id, status}`, `done {intent, confidence, outcome, ticket_id, approval_id, tools, guard_passed, summary_source, latency_ms}`, `error {code}`.

## Design

- **Identity per hop.** Chat key → principal → MCP token (`aud=rahro-mcp`) → backend token (`aud=rahro-backend`, one scope). Identity never comes from tool arguments. [ADR-0002](decisions/ADR-0002-mcp-auth-chain.md)
- **Code plans writes.** Triage picks the node, the node calls fixed tools, operation IDs derive from the turn key and are sent in MCP `_meta`. [ADR-0001](decisions/ADR-0001-deterministic-action-planning.md) · [ADR-0004](decisions/ADR-0004-rule-based-triage.md)
- **Idempotent writes.** The backend stores `(principal, operation_id)`, the payload hash and the result in the mutation's transaction. Identical retries replay, changed payloads get 409, a partial unique index allows one open refund per charge.
- **Turns outlive connections.** A turn runs as a background task and stores its events. A rerun after a crash reuses the backend's results instead of writing twice.
- **Durable approval.** The refund write and the `interrupt()` live in separate nodes. The operator decision is bound to ride, amount and policy version and resumes the thread once. [ADR-0003](decisions/ADR-0003-durable-operator-approval.md)
- **Grounded replies.** The cited rule must match the backend's policy version (`cancel-window@v2`). The output guard rejects PII, refund promises before approval and any number missing from tool results and citations. A failed check hands off instead of answering.
- **FAQ resolution.** A policy answer only reads. It links to the user's existing open question ticket. «مشکلم حل شد» closes it with `user_confirmed`, «هنوز مشکل دارم» reopens it, and a second complaint hands off. Dispute tickets can only be closed by an operator.

## Limits

- The two mock providers do not implement the handoff-summary schema, so the Compose run used the template summary. The LLM path is covered by tests with a stub provider. Phase 4 adds a deterministic summary to the mock.
- Triage confidence is heuristic (phase 5 evaluates it). Sessions use static demo keys. Locks are per process.
