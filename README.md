# Rahro LLM Gateway

The gateway exposes an OpenAI-compatible chat-completions subset for the Rahro support API. It maps one public alias to an ordered provider chain and supports JSON responses and SSE. The companion `support-rag` repository includes the live Compose workflow.

## Endpoints

| Route | Behavior |
|---|---|
| `GET /healthz`, `GET /readyz` | Gateway process and loaded configuration |
| `GET /v1/models` | Model alias in OpenAI list format, bearer key required |
| `POST /v1/chat/completions` | Authenticated JSON proxy or SSE relay |

The proxy replaces the alias with the configured provider model, sends provider credentials from the configured environment variable and propagates `X-Request-ID`. Downstream clients receive the attempt's provider name in `X-Gateway-Provider` when a successful response is committed.

## Failure behavior

- One attempt per provider within both its deadline and the overall request deadline. Connection errors, 408, 429, 5xx and invalid responses may advance the chain before commitment. Upstream redirects are not followed.
- Upstream validation and authorization errors terminate the chain and return a sanitized error. Exhaustion returns 502. Exhaustion due entirely to deadline failures, or expiration of the overall deadline, returns 504.
- SSE preserves complete LF/CRLF frames and flushes each one. The gateway waits for the first valid data frame. Subsequent failures terminate the stream without a synthetic `[DONE]` or a second model continuation. Disconnecting cancels any in-flight attempt.
- Request bodies are bounded to 64 KiB, JSON responses to 1 MiB and individual SSE frames to 256 KiB. Logs include the provider, outcome, status, elapsed time and request ID. They omit headers, prompts and response content.

## Local checks

```text
go fmt ./...
go vet ./...
go test -race -count=3 -timeout 60s ./...
```

The race detector requires CGO and a compatible C toolchain. The Go version and build dependencies can also come from the pinned Docker image.

For native development run `go run ./cmd/mockupstream` twice, set `MOCK_ADDR=127.0.0.1:8082` for the second process, set `GATEWAY_KEY` and run `go run ./cmd/gateway`. The default `configs/local.json` uses ports 8081 and 8082. Set `GATEWAY_CONFIG` to load a different configuration, or use the Compose demo to start everything together. The mock supports `ok`, `fail`, `rate_limit`, `reject`, `timeout`, `early_close`, `cut` and `hang_after`.

The phase 1 interface covers chat completions, model discovery and request correlation. Rate limits, cache, durable usage accounting and load measurements are planned for phase 4.
