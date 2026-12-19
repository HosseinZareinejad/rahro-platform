# ADR-0002: Redis token buckets for RPM and TPM, failing closed by default

## Context
Quotas must hold across replicas, cover both request count and token volume, and handle requests whose token usage is unknown until the response ends.

## Decision
- Two continuously refilled buckets per tenant (capacity per minute), checked and debited in one Lua script, so concurrent replicas cannot oversubscribe.
- TPM reserves an estimate up front: UTF-8 bytes / 4 for the prompt, plus `max_tokens` (512 if unset), plus 4 per message. After the response, the reservation is reconciled with provider-reported usage. Failed or cancelled requests with no committed output refund it. Committed responses without usage keep it, so unknown usage is never treated as free.
- A request larger than the whole TPM capacity is rejected immediately instead of waiting forever.
- Time comes from the gateway clock and is passed into the script, which keeps it deterministic and testable with a fake clock.
- `redis.on_error` is `deny` by default: when Redis is unreachable the gateway returns 503 and `/readyz` fails. `allow` is available for deployments that prefer availability over budget protection.

## Consequences
- A token bucket permits short bursts up to capacity, unlike a sliding window, and allows a smooth refill. The quota demo admitted the full bucket immediately, then one request per second.
- Clock skew between replicas shifts refill slightly. With replicas on one host this is negligible. Using Redis `TIME` would remove it at the cost of script determinism.
- Failing closed turns a Redis outage into a full outage for quota-enabled keys. The phase 4 run measured this explicitly.
