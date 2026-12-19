# ADR-0003: Exact-match cache only for explicitly public, deterministic requests

## Context
Caching LLM responses saves cost but can leak one user's answer to another or serve stale policy text.

## Decision
A response is cacheable only when all of these hold: the cache is enabled, the key has `allow_cache`, the alias is on the cache allowlist, the request is non-streaming, `temperature` is present and exactly 0, it has no tools or functions, and the caller sends `X-Gateway-Cache: public`. The key is the SHA-256 of the tenant, alias, the alias's routing revision, the `X-KB-Version` header and the canonical request JSON (keys sorted, numbers normalized). Only complete 200 JSON responses up to 256 KiB are stored. Responses carry `X-Cache: HIT|MISS|BYPASS`.

## Consequences
- Tenants never share entries. A KB version bump or a routing change invalidates entries without a flush.
- The support agent does not mark its requests public: its prompts contain conversation context. The cache is meant for anonymous FAQ traffic, and tests cover isolation and every bypass rule.
- Cache hits are counted separately in the ledger and refund their TPM reservation.
