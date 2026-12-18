import csv
import hashlib
import json
import random
import statistics
import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .answer import evidence_candidates, generate
from .corpus import DATA, Article, Audience, Chunk, corpus_hash, normalize
from .settings import ServingConfig
from .store import Mode, Retriever
from ..gateway_client import GatewayClient


class Gold(BaseModel):
    doc_id: str
    version: int
    fact_id: str
    char_start: int
    char_end: int


class Question(BaseModel):
    qid: str
    question: str = Field(min_length=1)
    type: str
    audience: Audience
    family: str
    answerable: bool
    gold: list[Gold]

    @property
    def facts(self) -> set[str]:
        return {span.fact_id for span in self.gold}


def load_questions(split: str, articles: list[Article]) -> list[Question]:
    questions = [
        Question.model_validate_json(line)
        for line in (DATA / f"eval/{split}.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    if len(questions) != 50 or len({q.qid for q in questions}) != 50:
        raise ValueError(f"{split} must contain 50 distinct questions")
    if len({normalize(q.question) for q in questions}) != len(questions):
        raise ValueError(f"duplicate normalized question in {split}")
    current = {
        (a.metadata.id, a.metadata.version): a
        for a in articles
        if a.metadata.status == "active" and not a.metadata.adversarial
    }
    for q in questions:
        if q.answerable != bool(q.gold):
            raise ValueError(f"invalid label {q.qid}")
        for g in q.gold:
            doc = current[g.doc_id, g.version]
            if doc.metadata.audience not in {q.audience, "both"}:
                raise ValueError(f"audience mismatch {q.qid}")
            if not any(
                (g.fact_id, g.char_start, g.char_end) == (e.fact_id, e.char_start, e.char_end)
                for e in doc.facts
            ):
                raise ValueError(f"gold offset mismatch {q.qid}")
    return questions


def validate_disjoint(dev: list[Question], test: list[Question]) -> None:
    if {fact for item in dev for fact in item.facts} & {
        fact for item in test for fact in item.facts
    }:
        raise ValueError("dev and test have overlapping fact families")
    if {q.family for q in dev} & {q.family for q in test}:
        raise ValueError("dev and test have overlapping scenario families")
    if {normalize(q.question) for q in dev} & {normalize(q.question) for q in test}:
        raise ValueError("dev and test have overlapping normalized questions")


def relevant(chunk: Chunk, gold: Gold, *, strict: bool = False) -> bool:
    if (chunk.doc_id, chunk.version) != (gold.doc_id, gold.version):
        return False
    overlap = max(0, min(chunk.char_end, gold.char_end) - max(chunk.char_start, gold.char_start))
    return overlap * (1 if strict else 2) >= gold.char_end - gold.char_start


def gains(question: Question, chunks: list[Chunk]) -> dict[str, float | None]:
    names = (
        "recall_at_5",
        "recall_at_10",
        "strict_recall_at_5",
        "hit_at_5",
        "all_facts_at_5",
        "mrr_at_10",
    )
    if not question.answerable:
        return dict.fromkeys(names)

    def recall(k: int, strict: bool = False) -> float:
        covered = {
            item.fact_id
            for c in chunks[:k]
            for item in question.gold
            if relevant(c, item, strict=strict)
        }
        return len(covered) / len(question.facts)

    at5 = recall(5)
    rr = next(
        (
            1 / rank
            for rank, chunk in enumerate(chunks[:10], 1)
            if any(relevant(chunk, gold) for gold in question.gold)
        ),
        0.0,
    )
    return dict(
        zip(
            names,
            (at5, recall(10), recall(5, True), float(at5 > 0), float(at5 == 1), rr),
            strict=True,
        )
    )


def percentiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)], 3),
    }


def summarize(rows: list[dict[str, Any]], by_type: bool = True) -> dict[str, Any]:
    rated = [row for row in rows if row["answerable"]]
    metric_names = list(rows[0]["metrics"]) if rows else []
    stages = {"total"} | {stage for row in rows for stage in row["latency_ms"]}
    metrics: dict[str, Any] = {
        "n": len(rows),
        "answerable": len(rated),
        **{
            key: round(statistics.mean(row["metrics"][key] for row in rated), 6) if rated else None
            for key in metric_names
        },
    }
    metrics["latency_ms"] = {
        stage: percentiles([row["latency_ms"][stage] for row in rows if stage in row["latency_ms"]])
        for stage in sorted(stages)
    }
    metrics["truncated_inputs"] = sum(row["truncated"] for row in rows)
    if by_type:
        metrics["by_type"] = {
            label: summarize([row for row in rows if row["type"] == label], False)
            for label in sorted({row["type"] for row in rows})
        }
    return metrics


async def evaluate_retrieval(
    retriever: Retriever,
    questions: list[Question],
    mode: Mode,
    limit: int,
) -> list[dict[str, Any]]:
    # Warm model sessions and connections once per configuration.
    await retriever.retrieve("راهنمای پشتیبانی رهرو", mode=mode, limit=limit)
    rows = []
    for q in questions:
        start = time.perf_counter()
        retrieval = await retriever.retrieve(q.question, q.audience, mode, limit)
        total = round((time.perf_counter() - start) * 1000, 3)
        candidates = evidence_candidates(retrieval)
        rows.append(
            {
                "qid": q.qid,
                "question": q.question,
                "family": q.family,
                "type": q.type,
                "audience": q.audience,
                "answerable": q.answerable,
                "gold": [item.model_dump() for item in q.gold],
                "metrics": gains(q, [hit.chunk for hit in retrieval.hits]),
                "latency_ms": {"total": total, **retrieval.timings_ms},
                "truncated": retrieval.truncated,
                "first_evidence_score": candidates[0].hit.score if candidates else None,
                "first_evidence_fact": candidates[0].evidence.fact_id if candidates else None,
                "hits": [
                    {
                        "chunk_id": hit.chunk.chunk_id,
                        "doc_id": hit.chunk.doc_id,
                        "version": hit.chunk.version,
                        "char_start": hit.chunk.char_start,
                        "char_end": hit.chunk.char_end,
                        "score": hit.score,
                        "retrieval_score": hit.retrieval_score,
                    }
                    for hit in retrieval.hits
                ],
            }
        )
    return rows


def select_threshold(rows: list[dict[str, Any]]) -> tuple[float, dict[str, float]]:
    scores = sorted(
        {row["first_evidence_score"] for row in rows if row["first_evidence_score"] is not None}
    )
    pos = [row for row in rows if row["answerable"]]
    neg = [row for row in rows if not row["answerable"]]
    if not scores or not pos or not neg:
        raise ValueError("calibration requires ranked evidence and both question classes")
    best: tuple[float, float] = (-1, 0)
    metrics: dict[str, float] = {}
    for tau in [scores[0] - 1.0, *scores, scores[-1] + 1.0]:
        useful = sum(
            row["first_evidence_score"] is not None
            and row["first_evidence_score"] >= tau
            and row["first_evidence_fact"] in {g["fact_id"] for g in row["gold"]}
            for row in pos
        ) / len(pos)
        rejected = sum(
            row["first_evidence_score"] is None or row["first_evidence_score"] < tau for row in neg
        ) / len(neg)
        objective = (useful + rejected) / 2
        if (objective, tau) > best:
            best = (objective, tau)
            metrics = {
                "dev_gate_objective": objective,
                "dev_correct_first_evidence_coverage": useful,
                "dev_unanswerable_rejected": rejected,
            }
    return best[1], metrics


def bootstrap_delta(
    a: list[dict[str, Any]], b: list[dict[str, Any]], seed: int = 1701
) -> dict[str, Any]:
    """Resample connected fact families so multi-hop cases stay with related paraphrases."""
    right = {row["qid"]: row for row in b}
    families: dict[str, str] = {}

    def root(key: str) -> str:
        while families.get(key, key) != key:
            key = families[key]
        return key

    for row in a:
        if row["answerable"]:
            lead, *others = sorted({item["fact_id"] for item in row["gold"]})
            for other in others:
                families[root(other)] = root(lead)
    groups: dict[str, list[float]] = {}
    for row in a:
        if row["answerable"]:
            name = root(row["gold"][0]["fact_id"])
            delta = right[row["qid"]]["metrics"]["recall_at_5"] - row["metrics"]["recall_at_5"]
            groups.setdefault(name, []).append(delta)
    sampler = random.Random(seed)
    blocks = list(groups.values())
    estimates = sorted(
        statistics.mean(d for block in sampler.choices(blocks, k=len(blocks)) for d in block)
        for _ in range(2000)
    )
    return {
        "recall_at_5_delta": statistics.mean(d for block in blocks for d in block),
        "ci95": [estimates[50], estimates[1949]],
        "families": len(blocks),
        "resamples": 2000,
        "seed": seed,
    }


async def evaluate_answers(
    retriever: Retriever,
    gateway: GatewayClient,
    questions: list[Question],
    config: ServingConfig,
    method: Any,
) -> list[dict[str, Any]]:
    output = []
    await retriever.retrieve(
        "راهنمای پشتیبانی رهرو", mode=config.mode, limit=config.candidate_limit
    )
    for q in questions:
        start = time.perf_counter()
        retrieval = await retriever.retrieve(
            q.question, q.audience, config.mode, config.candidate_limit
        )
        trace = uuid.uuid4().hex
        answer = await generate(gateway, q.question, retrieval, trace, config.threshold, method)
        cited = [item.model_dump() for item in answer.citations]
        correct = [
            any(
                (c.fact_id, c.doc_id, c.version, c.char_start, c.char_end)
                == (g.fact_id, g.doc_id, g.version, g.char_start, g.char_end)
                for g in q.gold
            )
            for c in answer.citations
        ]
        picked = {citation.fact_id for citation in answer.citations}
        fidelity = sum(
            any(
                c.quote == entry.evidence.quote and c.chunk_id == entry.hit.chunk.chunk_id
                for entry in evidence_candidates(retrieval)
            )
            for c in answer.citations
        )
        output.append(
            {
                "qid": q.qid,
                "question": q.question,
                "type": q.type,
                "audience": q.audience,
                "trace_id": trace,
                "answerable": q.answerable,
                "gold_facts": sorted(q.facts),
                "answer": answer.answer,
                "citations": cited,
                "citations_matching_gold": sum(correct),
                "supported_exact_quotes": fidelity,
                "grade": ("correct" if answer.abstain else "incorrect")
                if not q.answerable
                else "correct"
                if picked == q.facts
                else "partial"
                if picked & q.facts
                else "incorrect",
                "abstain": answer.abstain,
                "abstain_reason": answer.abstain_reason,
                "provider": answer.provider,
                "usage": answer.usage,
                "gateway_first_event_ms": answer.gateway_first_event_ms,
                "answer_latency_ms": round((time.perf_counter() - start) * 1000, 3),
                "retrieval_ms": retrieval.timings_ms,
            }
        )
    return output


def summarize_answers(rows: list[dict[str, Any]]) -> dict[str, Any]:
    answerable = [row for row in rows if row["answerable"]]
    ood = [row for row in rows if not row["answerable"]]
    citations = sum(len(row["citations"]) for row in rows)
    return {
        "n": len(rows),
        "answerable": len(answerable),
        "unanswerable": len(ood),
        "graded": {
            grade: sum(row["grade"] == grade for row in rows)
            for grade in ("correct", "partial", "incorrect")
        },
        "citations": citations,
        "citations_matching_gold": sum(row["citations_matching_gold"] for row in rows),
        "supported_exact_quotes": sum(row["supported_exact_quotes"] for row in rows),
        "false_abstain": sum(row["abstain"] for row in answerable),
        "correct_abstain": sum(row["abstain"] for row in ood),
        "answered_with_usage": sum(row["usage"] is not None for row in rows),
        "answer_latency_ms": percentiles([row["answer_latency_ms"] for row in rows]),
        "gateway_first_event_ms": percentiles(
            [
                row["gateway_first_event_ms"]
                for row in rows
                if row["gateway_first_event_ms"] is not None
            ]
        ),
    }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


def write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
            for row in rows
        ),
        encoding="utf-8",
    )


def review_sheet(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        keys = [
            "qid",
            "question",
            "answer",
            "gold_facts",
            "citations",
            "grade",
            "human_grade",
            "notes",
        ]
        writer = csv.DictWriter(file, fieldnames=keys)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    **{key: row.get(key, "") for key in keys},
                    "citations": json.dumps(row["citations"], ensure_ascii=False),
                }
            )


def fingerprints(articles: list[Article]) -> dict[str, str]:
    return {
        "corpus": corpus_hash(articles),
        **{
            name: hashlib.sha256(
                (DATA / f"eval/{name}.jsonl").read_text(encoding="utf-8").encode()
            ).hexdigest()
            for name in ("dev", "test")
        },
    }
