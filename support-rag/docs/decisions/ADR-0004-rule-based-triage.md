# ADR-0004: Rule-based Persian triage for the first release

## Context
Routing decides whether the agent answers, reads a ride, writes a ticket or hands off. The spec asks for a confidence score and a tuned handoff threshold.

## Decision
A transparent regex rule set on normalized Persian text (digits, half-spaces and Arabic letters unified). Hard precedence for safety and explicit human requests. Confidence is a heuristic: rule weight minus a penalty when another strong intent also matches. Messages with domain words but no rule match go to grounded policy answers, which abstain on weak evidence. Out-of-scope text gets a fixed refusal instead of a handoff.

## Consequences
- Every routing decision can be traced to the pattern that matched.
- The score is self-assigned and not a calibrated probability. Phase 5 measures accuracy by score band on held-out scenarios and reports the handoff threshold trade-off.
- An LLM or embedding classifier can later run as the fallback for low-margin cases without changing the graph.
