from collections import Counter, defaultdict

BUCKETS = (10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000)


class RagTelemetry:
    def __init__(self) -> None:
        self.outcomes: Counter[str] = Counter()
        self.counts: Counter[str] = Counter()
        self.sums: defaultdict[str, float] = defaultdict(float)
        self.buckets: Counter[tuple[str, int]] = Counter()

    def record(self, outcome: str, timings_ms: dict[str, float]) -> None:
        self.outcomes[outcome] += 1
        for stage, ms in timings_ms.items():
            self.sums[stage] += ms / 1000
            self.counts[stage] += 1
            for upper in BUCKETS:
                if ms <= upper:
                    self.buckets[stage, upper] += 1

    def render(self) -> str:
        name = "rahro_rag_stage_seconds"
        lines = [
            "# TYPE rahro_rag_chat_total counter",
            *[
                f'rahro_rag_chat_total{{outcome="{outcome}"}} {self.outcomes[outcome]}'
                for outcome in ("answered", "abstained", "error")
            ],
            f"# TYPE {name} histogram",
        ]
        for stage in sorted(self.counts):
            lines.extend(
                f'{name}_bucket{{stage="{stage}",le="{bound / 1000:g}"}} {self.buckets[stage, bound]}'
                for bound in BUCKETS
            )
            lines.extend(
                [
                    f'{name}_bucket{{stage="{stage}",le="+Inf"}} {self.counts[stage]}',
                    f'{name}_count{{stage="{stage}"}} {self.counts[stage]}',
                    f'{name}_sum{{stage="{stage}"}} {self.sums[stage]:.9f}',
                ]
            )
        return "\n".join(lines) + "\n"
