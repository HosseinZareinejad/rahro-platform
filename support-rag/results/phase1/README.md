# Phase 1 verification

The [recorded run](compose-checks.json) identifies both source revisions and the Docker and Compose versions. It includes a request ID and the observed gateway attempts for each live check. The [demo transcript](demo-response.json) shows the Persian answer, citation and terminal status. The mock responses and policies are synthetic. Request timing in the run is diagnostic and does not measure production latency or throughput.

| Live check | Verified outcome |
|---|---|
| Normal | The API returned cited Persian policy text from A, then abstained on a question outside the fixture. The two routes rejected missing credentials. |
| Provider returns 503 | The gateway completed the request through B. |
| Provider container stopped | A connection attempt failed and B returned the complete answer. |
| Provider deadline expires | A observed cancellation and B returned the complete answer. |
| Provider returns 429 | The gateway tried B within the same request budget. |
| Stream closes on a partial first event | The gateway ignored the upstream heartbeat, discarded the partial event and completed the request through B. |
| Stream closes after the first complete event | B was never called. FastAPI emitted a terminal error without any answer text. |
| Provider returns 422 | The gateway stopped the chain and the API returned a sanitized error. |
| Both providers fail | The API emitted the unavailable error. |
| Both provider attempts time out | The API emitted the timeout error. |
| Client disconnects from FastAPI | The primary observed cancellation before its deadline. The backup received no call. |

Use the [README](../../README.md) to reproduce the suite. Go 1.26.12 passed formatting, vet and three runs with the race detector. Python passed formatting, lint, strict type checking, dependency consistency and all 16 pytest cases on Windows with Python 3.11.9 and in the Linux container with Python 3.12.16. The GitHub workflows are configured in each repository. This report records local runs.
