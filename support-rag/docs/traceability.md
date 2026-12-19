# Requirements traceability

Status: **done** (code + test or recorded run), **partial** (some of the evidence), **open**.

| # | Requirement | Status | Evidence |
|---|---|---|---|
| R1 | Multi-provider routing | partial | Alias → chain config, capability skips (`TestAliasesKeysAndCapabilities`). Failover between two real llama.cpp inference servers under traffic (`llm-gateway/results/failover`). Both run the same engine and model. No external API vendor was used. |
| R2 | Fallback + circuit breaker | done | `TestOpenCircuitIsSkippedThenProbed`, `TestConnectTimeoutFailsOverQuickly`, chaos and outage runs in `llm-gateway/results/phase4`, real-server kill and restart in `llm-gateway/results/failover` |
| R3 | Rate limiting (RPM + TPM, Redis) | done | `TestRequestQuotaReturnsRetryAfterAndRefills`, `TestQuotaIsSharedAcrossReplicas`, two-replica run |
| R4 | Streaming/SSE | done | Phase 1 suite (11/11 after phase 4), TTFT metric, streaming k6 run |
| R5 | Caching | done | `TestCachePolicyAndIsolation` (MISS/HIT/BYPASS, tenant and KB isolation) |
| R6 | Token/cost tracking | done | `TestUsageCostAndLedger`, `TestStreamWithoutUsageIsCountedUnknown`, Redis ledger |
| R7 | High throughput, low latency | done | Paired direct/proxy runs, overhead histogram, rate steps |
| R8 | KB ingestion | done | Phase 2 alias switch and replay report |
| R9 | Chunking strategies | done | Phase 2 runs A vs B |
| R10 | Embedding models | done | E5 vs MiniLM (phase 2) |
| R11 | Qdrant named vectors, filters | done | Phase 2 |
| R12 | Hybrid retrieval (RRF) | done | Phase 2 run D |
| R13 | Reranking ablation | done | E5 token reranking and the BGE cross-encoder, each selected on dev and confirmed once on held-out (`results/phase2/bge`). BGE: +4.8 pp held-out Recall@5 over the E5 lock, at about 10× the latency. |
| R14 | MCP server with auth, scoping, audit | done | `test_backend.py`, MCP discovery record, audit log rows |
| R15 | MCP client | done | The agent uses the official MCP client over streamable HTTP. Raw JSON-RPC discovery is recorded. Not exercised in the MCP Inspector UI. |
| R16 | Ticket triage | done | Category and priority per intent, scenario checks on backend rows |
| R17 | Intent classification + confidence | done | Phase 5 accuracy, macro-F1, accuracy by confidence band, threshold sweep |
| R18 | Context-aware responses | done | Cited rule + ride facts from MCP in one reply (phase 3 transcript) |
| R19 | Tool execution, tool-selection accuracy | done | Write-tool precision and recall per split (phase 5) |
| R20 | Guardrails | done | PII masking, injection heuristics, output guard. Red team 15/15. |
| R21 | Human-in-the-loop escalation | done | Handoff P/R per split, durable approval interrupt, operator API |
| R22 | Context memory, state | done | Postgres checkpointer, restart during approval (Compose and kind) |
| R23 | Structured outputs | done | Pydantic schemas, JSON-schema handoff summary (5/5 valid with Qwen) |
| R24 | Tracing | done | Langfuse traces (`results/phase5/langfuse`) |
| R25 | Automated evaluation pipelines | done | `scripts.eval_agent`, `scripts.agent_gate` in CI, failing degraded run |
| R26 | Prometheus/Grafana | done | Provisioned dashboards and alert rules. Observed `GatewayCircuitOpen`. |
| R27 | LLM serving & inference | done | llama.cpp benchmark, real requests through the Go gateway |
| R28 | Docker, Kubernetes | done | Compose profiles, Helm chart on kind, failed rollout and rollback, gateway HPA with metrics-server observed scaling 2 → 6 → 2 (`results/phase6`) |
| R29 | Go + Python async | done | Both repositories, race tests, cancellation tests |
| R30 | Automated ticket resolution | done | FAQ resolve and reopen on backend state (scenarios S-D07, S-T06, S-T07) |
| R31 | Collaboration and ownership | partial | Versioned API contract, runbook, ADRs. No outside reviewer or clean-checkout reproduction by another developer. |
