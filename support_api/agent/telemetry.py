"""Prometheus text metrics for agent turns, tools, handoffs and guard failures.

Labels are bounded: outcome, tool name, tool status, handoff reason and guard
type come from fixed code paths. No user, ticket or conversation IDs.
"""

from collections import Counter, defaultdict

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)


class AgentTelemetry:
    def __init__(self) -> None:
        self.turns: Counter[str] = Counter()
        self.tools: Counter[tuple[str, str]] = Counter()
        self.tool_seconds: defaultdict[str, float] = defaultdict(float)
        self.handoffs: Counter[str] = Counter()
        self.guards: Counter[str] = Counter()
        self.latency_buckets: Counter[float] = Counter()
        self.latency_sum = 0.0
        self.latency_count = 0

    def turn(self, outcome: str, seconds: float) -> None:
        self.turns[outcome[:40]] += 1
        self.latency_sum += seconds
        self.latency_count += 1
        for bound in BUCKETS:
            if seconds <= bound:
                self.latency_buckets[bound] += 1

    def tool(self, name: str, status: str, latency_ms: float) -> None:
        self.tools[name[:40], status[:40]] += 1
        self.tool_seconds[name[:40]] += latency_ms / 1000

    def handoff(self, reason: str) -> None:
        self.handoffs[reason[:40]] += 1

    def guard(self, kind: str) -> None:
        self.guards[kind[:40]] += 1

    def render(self) -> str:
        lines = ["# TYPE rahro_agent_turns_total counter"]
        lines += [
            f'rahro_agent_turns_total{{outcome="{k}"}} {v}' for k, v in sorted(self.turns.items())
        ]
        lines.append("# TYPE rahro_agent_tool_calls_total counter")
        lines += [
            f'rahro_agent_tool_calls_total{{tool="{t}",status="{s}"}} {v}'
            for (t, s), v in sorted(self.tools.items())
        ]
        lines.append("# TYPE rahro_agent_tool_seconds_total counter")
        lines += [
            f'rahro_agent_tool_seconds_total{{tool="{t}"}} {v:.6f}'
            for t, v in sorted(self.tool_seconds.items())
        ]
        lines.append("# TYPE rahro_agent_handoffs_total counter")
        lines += [
            f'rahro_agent_handoffs_total{{reason="{k}"}} {v}'
            for k, v in sorted(self.handoffs.items())
        ]
        lines.append("# TYPE rahro_agent_guard_failures_total counter")
        lines += [
            f'rahro_agent_guard_failures_total{{type="{k}"}} {v}'
            for k, v in sorted(self.guards.items())
        ]
        lines.append("# TYPE rahro_agent_turn_seconds histogram")
        lines += [
            f'rahro_agent_turn_seconds_bucket{{le="{b:g}"}} {self.latency_buckets[b]}'
            for b in BUCKETS
        ]
        lines += [
            f'rahro_agent_turn_seconds_bucket{{le="+Inf"}} {self.latency_count}',
            f"rahro_agent_turn_seconds_count {self.latency_count}",
            f"rahro_agent_turn_seconds_sum {self.latency_sum:.6f}",
        ]
        return "\n".join(lines) + "\n"
