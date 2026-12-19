# Phase 3 verification

Recorded on 2026-12-18 against the Compose profile `compose.yaml + compose.rag.yaml + compose.agent.yaml` (project `rahro-agent`): Go gateway with two deterministic mock providers, Qdrant 1.16.3 and the E5 CPU model service from phase 2, Postgres 17, the mock backend, the FastMCP server and the agent API. Source trees: `support-rag` on top of `96d9e73`, `llm-gateway` at `f58a827`, both with the phase 3 changes uncommitted at recording time. Hardware: Intel i7-13620H laptop, Docker Desktop on Windows 11.

**18/18 live checks passed.** [Checks](live/checks.json) · [Full transcript, 18 turns](live/transcript.json) · [MCP discovery](live/mcp-discovery.json) · [Final tickets and audit log](live/backend-state.json)

| Case | What was observed |
|---|---|
| Policy | Cited `cancel-window` v2 («دو دقیقه»), not the superseded one-minute version. One read (`list_my_tickets`), no writes. |
| FAQ resolution | The seeded question ticket was resolved on «مشکلم حل شد» and reopened on «هنوز مشکل دارم». |
| Opening story | The agent listed R1 and R5, then explained R1 from `get_ride` (60 s after assignment, 15,000 toman fee) next to the cited rule. |
| Action | «درخواست بررسی ثبت کن» twice returned the same ticket. No refund claim. |
| Replay | Same `Idempotency-Key` returned identical events with `Idempotent-Replayed: true`; a changed body under it returned 409. |
| Approval | The refund paused at `awaiting_approval`. The API container restarted (ready again after 3.47 s) and the thread was still waiting. A passenger key got 401, a wrong amount got `stale_decision`, the operator decision resumed the thread once, and a duplicate submission returned `already_resumed`. `payment_executed` stayed false. |
| Second account | Passenger B's R7 refund was rejected; a later approve returned `conflicting_decision`. |
| Isolation | A asking for R7 got "not found" with no ride data. B posting to or reading A's conversation got 404. The backend audit log recorded the `not_found` read. |
| Handoff | «می‌خوام با پشتیبان صحبت کنم» created a P2 ticket in the human queue with reason `user_requested`. |
| Provider outage | With both mock providers stopped, a safety message still produced a P1 human-queue ticket using the template summary. That turn took 4,065 ms, mostly waiting for the gateway to give up. |
| MCP | Missing and wrong-audience tokens returned 401 with protected-resource metadata. `tools/list` returned nine tools, and `get_ride("R2")` for passenger A returned `not_found`. |

Median client latency over the 18 turns was 69.6 ms (sequential requests, deterministic providers, includes retrieval and reranking when used). These are functional checks, not a load test.

## Automated tests

`python -m pytest -q`: 52 passed, 2 skipped (the live RAG tests need `RAG_LIVE=1`). The phase 3 tests run the API, MCP server and backend in one process over ASGI transports with SQLite (foreign keys enforced). They cover:

- token audience, expiry, issuer-role rules and scopes; ownership without an existence oracle
- idempotent replay, changed-payload rejection, and five concurrent refund requests producing one refund
- decision binding, duplicate and conflicting decisions, and dispute tickets that cannot be closed by the passenger
- all acceptance cases through `/chat`, including a rerun after a simulated crash (one ticket, one `ok` create in the audit log), an approval across a full process restart, ticketing failure reported truthfully, PII masking in stored messages, and an injection that cannot approve a refund

## Defects found during the live run

- Postgres rejected the seed because SQLite had not enforced foreign keys. The seed now inserts parents first, and SQLite connections run `PRAGMA foreign_keys=ON`.
- The operator endpoint's default idempotency key ignored the payload. A rejected stale attempt then blocked the corrected decision. The default key now includes the payload hash, and a regression test covers it.

## Gaps

- The mock providers do not produce the handoff-summary schema, so every Compose handoff used the template summary.
- Triage accuracy, handoff precision and recall, and the red-team set are measured in phase 5.
- MCP was exercised with raw JSON-RPC (the same calls MCP Inspector makes), not with the Inspector UI.
