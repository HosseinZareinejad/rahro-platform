# ADR-0003: Refund approvals as a backend record plus a LangGraph interrupt

## Context
A refund needs a human decision. The conversation must pause, survive restarts, resume exactly once and never show "approved" before an operator decides.

## Decision
- `request_refund` (MCP → backend) derives the amount from the captured fee, checks the policy and writes a `refund` (`pending_approval`) and an `approval` bound to ride, amount and policy version. A partial unique index allows at most one open refund per charge.
- The graph writes the request in one node and calls `interrupt()` in a separate `await_approval` node, so a replayed node never repeats the write.
- Checkpoints go to Postgres (`AsyncPostgresSaver`) under `thread_id = rahro:<user>:<conversation>`.
- `POST /operator/approvals/{id}` requires an operator key. The backend rejects stale bindings, expired approvals and conflicting decisions. An identical resubmission replays. The default idempotency key covers the whole payload, so a rejected stale attempt cannot block the corrected one.
- An `agent_approval_waits` row is claimed with a conditional update before resuming, so duplicate or concurrent decisions resume the thread once.
- After resuming, the node re-reads the approval through MCP and only reports the backend's state.

## Consequences
- The recorded run restarted the API container during the pause and resumed from the persisted checkpoint.
- No payment is executed. `payment_executed` stays false in every response.
- In-process locks serialize turns per conversation. Two API replicas would also need a database lock per thread.
