# ADR-0001: Code plans write actions; the model does not pick tools

## Context
The agent can create tickets, request refunds and escalate. A model that selects tools and arguments freely could repeat a write, pick another user's ride ID from a prompt injection or promise a refund. The local CPU profile also has no reliable tool-calling model.

## Options
1. LLM ReAct loop over all MCP tools.
2. LLM tool selection with a validation layer.
3. Deterministic routing on a triage result; code calls fixed tools with arguments taken from tool results and trusted state.

## Decision
Option 3 for the release. Triage decides the intent. Each graph node calls a fixed sequence of MCP tools. Ride IDs come from the user's own ride list or an explicit ID that the backend checks for ownership. Operation IDs come from the turn key, never from model output.

## Consequences
- Tool-selection accuracy becomes a property of triage and is measured per scenario (phase 5).
- Replies are templates over tool results and cited quotes, so the output guard can check every number against its source.
- Free-form generation is limited to the optional handoff summary, which is validated against a schema and falls back to a template.
- Adding an LLM planner later means validating its proposed calls against the same guards.
