# Phase 1 design and troubleshooting

```mermaid
sequenceDiagram
    participant C as Chat client
    participant A as FastAPI
    participant G as Go gateway
    participant P as Mock provider A
    participant B as Mock provider B
    C->>A: POST /chat
    A-->>C: meta and status
    A->>G: Chat completion, same X-Request-ID
    G->>P: First attempt
    P-->>G: 503 before response commit
    G->>B: Fallback with remaining deadline
    B-->>G: Draft SSE and DONE
    G-->>A: Complete SSE frames
    A->>A: Validate schema and approved Persian answer
    A-->>C: citations, token and done
```

## Decisions

**Keep provider retries in Go.** A chain attempt uses the request context and its own timeout. The API sets a separate overall deadline longer than the configured gateway deadline. One attempt per provider prevents duplicate same-provider transport retries. The outage scenarios use deterministic mocks so transport failures can be reproduced without provider keys.

**Commit a stream at the first complete, valid data event.** HTTP response headers and heartbeat comments from an upstream can precede usable data. The gateway waits for a complete data event before writing to the client. A provider failure before that boundary is eligible for fallback. After commitment, ending without `[DONE]` preserves the partial-stream outcome for the caller. The API turns that outcome into an error event and discards buffered draft text.

**Stream statuses while validating answers.** The fixture returns strictly shaped JSON. Publishing the draft before validation could expose an unsupported statement or stale quote. The API emits statuses immediately, then sends validated answer text. The Persian fixture contains one active rule, a superseded rule and two sample riders reserved for future tool scenarios. The approved-answer check makes the initial demo deterministic.

**Keep the Go service and support API independently buildable.** Compose builds the gateway from the sibling directory and joins the services on one private network. Both runtime base images are pinned by digest. For hosted integration CI, dispatch the workflow with the full gateway commit SHA. GitHub repositories and image publication are release tasks.

## Troubleshooting

| Symptom | Inspect |
|---|---|
| Docker pipe error or engine unavailable | Check that Docker Desktop is running and `docker version` shows both client and server. |
| Port 8000 already in use | Set `CHAT_PUBLISH=127.0.0.1:8009` and recreate the API service. |
| API waits on gateway health | Check `docker compose ps`, then `docker compose logs gateway api`. Verify that the mounts and keys agree. |
| Client gets an HTTP 401 | Use the chat key for the API. The API uses a different key to reach the gateway. |
| The stream ends in `error` | Look for the trace ID from `meta` in the gateway logs and inspect each provider attempt. |
| Test results seem stale | Rebuild both images from the current directories before using `--skip-build`. |

The gateway health and model list reflect service configuration. The mock health checks remain available during injected completion failures. Treat throughput and quality as unmeasured in this phase.
