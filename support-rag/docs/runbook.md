# Operator runbook (local demo deployment)

Scope: the kind cluster from `deploy/kind-config.yaml` with the `rahro-platform` Helm chart, or the Compose profiles. Not a production runbook: there is no on-call rotation, paging or SLO.

## What runs where

| Component | kind release | Compose agent profile |
|---|---|---|
| Go gateway (2 replicas, or 2–6 with the HPA), Redis, two mock providers | in cluster | `compose.yaml` + `compose.agent.yaml` |
| Postgres (backend + agent state, PVC) | in cluster | `compose.agent.yaml` |
| Mock backend, MCP server, agent API | in cluster | `compose.agent.yaml` |
| Qdrant, E5 model service (RAG) | **outside**; the in-cluster API uses the lexical knowledge stand-in | `compose.rag.yaml` |
| Langfuse, Prometheus, Grafana | **outside** | `compose.observability.yaml` |
| llama.cpp + Qwen | **outside** | manual `docker run` (see phase 5 guide) |

## Health signals

- `GET /readyz` on the API: gateway alias reachable (and Qdrant + models when RAG is on). On the gateway: config loaded and Redis reachable while quotas fail closed. On the backend: database reachable.
- Gateway alerts (`llm-gateway/deploy/prometheus/alerts.yml`): `GatewayCircuitOpen`, `GatewayHighErrorRate`, `GatewayHighP99Latency`, `GatewayQuotaBackendDown`, and for the agent `AgentToolErrors`.
- Agent metrics `GET /metrics/agent`: turn outcomes, tool calls by status, handoff reasons, guard failures.

## Common failures

| Symptom | Likely cause | Check | Action |
|---|---|---|---|
| Chat `error: tool_unavailable` | MCP server or backend down | `kubectl get pods -l app=mcp`, backend `/readyz` | Restart the pod. Writes are idempotent, so clients can replay the same `Idempotency-Key`. |
| Every gateway response is 503 `quota_unavailable` | Redis unreachable while quotas fail closed | gateway `/readyz` = 503, `GatewayQuotaBackendDown` | Restore Redis. Only if budget protection may be waived, set `redis.on_error: allow`. |
| Latency up, `fallbacks_total` rising | A provider is failing, breaker absorbing | `rahro_gateway_circuit_state`, `upstream_attempts_total` by outcome | No action while the fallback provider is healthy. Investigate the failing provider. |
| Refund stuck at `waiting_for_approval` | Operator has not decided, or a resume failed | `GET /operator/approvals`, `agent_approval_waits.status` | Re-submit the same decision: it replays, and resumption is claimed once. |
| Gateway HPA shows `<unknown>` CPU | metrics-server missing or not ready | `kubectl top pods`, `kubectl -n kube-system get pods -l k8s-app=metrics-server` | Install `deploy/metrics-server` (mirror overlay if the image cannot be pulled). The HPA keeps the current replica count until metrics return. |
| Gateway rollout stuck | New pods not ready | `kubectl get pods -l app=gateway`, `kubectl get endpoints gateway`, `kubectl describe deployment gateway` | `helm rollback rahro`; old replicas keep serving (`maxUnavailable: 0`). |

## Rollback procedure (rehearsed in phase 6)

```powershell
helm --kube-context kind-rahro history rahro
kubectl --context kind-rahro get pods -l app=gateway
kubectl --context kind-rahro get endpoints gateway
helm --kube-context kind-rahro rollback rahro --wait --timeout 180s
kubectl --context kind-rahro rollout status deployment/gateway
python -m scripts.k8s_drill --output results/local/phase6   # replays the chat smoke
```

## Data safety notes

- No payment is ever executed. An approval only records the operator decision (`payment_executed: false`).
- Replaying a chat turn or an operator decision is safe. Identical payloads replay; changed payloads under the same key are rejected.
- Deleting the Postgres PVC loses tickets, approvals and conversation checkpoints. The seed runs again on an empty database.
