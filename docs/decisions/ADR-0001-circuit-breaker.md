# ADR-0001: Hand-written consecutive-failure circuit breaker

## Context
A failing provider costs every request its timeout before fallback. The chain should skip a provider that keeps failing and test it again later.

## Options
`sony/gobreaker` (count- or ratio-based windows) or about 100 lines of our own.

## Decision
Our own breaker per provider: closed → open after N consecutive failures → after `open_for` exactly one half-open probe → closed on success, open again on failure. Failures are connection errors, timeouts, 408/429/5xx, invalid responses and streams cut after commitment. A 4xx rejection counts as a healthy provider. A client cancellation releases the probe without a verdict.

## Consequences
- The state machine is small enough to test exhaustively with a fake clock (`TestBreakerStateMachine`) and to explain line by line.
- Consecutive counting reacts to a hard outage, not to a steady error ratio. In the 30% chaos run, errors were spread evenly, so the circuit stayed closed and every failure was absorbed by fallback. An error-rate window would be the next step if partial degradation should also shed load.
- State is per replica. Two replicas each discover an outage independently.
