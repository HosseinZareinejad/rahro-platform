"""Policy evidence for the agent.

``RagKnowledge`` uses the phase 2 retrieval path (Qdrant, E5, reranking and
quote-validated extraction). ``LexicalKnowledge`` is a small deterministic
stand-in for tests and the no-model smoke profile; it scores active fact
sentences by token overlap and never runs in the measured RAG evaluation.
"""

import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..gateway_client import GatewayClient
from ..rag.answer import generate, redact_question
from ..rag.corpus import DATA, Audience, lexical_tokens, load_corpus
from ..rag.store import Retriever

# Fixed queries per action intent: the cited rule should not depend on phrasing.
POLICY_QUERIES = {
    "cancel-window": "لغو سفر تا چند دقیقه پس از تخصیص راننده رایگان است",
    "cancel-after": "هزینهٔ لغو دیرهنگام سفر عادی شهری چقدر است",
}


@dataclass(frozen=True)
class Cited:
    doc_id: str
    version: int
    fact_id: str
    title: str
    quote: str
    char_start: int
    char_end: int


@dataclass
class KnowledgeResult:
    answer: str
    citations: list[Cited]
    abstain: bool
    reason: str | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)


class Knowledge(Protocol):
    async def answer(self, question: str, request_id: str) -> KnowledgeResult: ...


class RagKnowledge:
    def __init__(
        self,
        retriever: Retriever,
        gateway: GatewayClient,
        audience: Audience,
        mode: str,
        limit: int,
        threshold: float,
        generation: str,
    ) -> None:
        self.retriever = retriever
        self.gateway = gateway
        self.audience = audience
        self.mode = mode
        self.limit = limit
        self.threshold = threshold
        self.generation = generation

    async def answer(self, question: str, request_id: str) -> KnowledgeResult:
        results = await self.retriever.retrieve(
            redact_question(question),
            self.audience,
            self.mode,  # type: ignore[arg-type]
            self.limit,
        )
        grounded = await generate(
            self.gateway,
            question,
            results,
            request_id,
            self.threshold,
            self.generation,  # type: ignore[arg-type]
        )
        citations = [
            Cited(c.doc_id, c.version, c.fact_id, c.title, c.quote, c.char_start, c.char_end)
            for c in grounded.citations
        ]
        return KnowledgeResult(
            grounded.answer,
            citations,
            grounded.abstain,
            grounded.abstain_reason,
            results.timings_ms,
        )


ABSTAIN = (
    "برای پاسخ دقیق به این سؤال در قوانین رهرو اطلاعات کافی پیدا نکردم. "
    "می‌توانید موضوع را از پشتیبانی پیگیری کنید."
)


class LexicalKnowledge:
    """Token-overlap lookup over active, non-adversarial facts (test and smoke profile)."""

    def __init__(self, directory: Path = DATA / "kb", audience: Audience = "passenger") -> None:
        self.facts: list[tuple[Cited, Counter[str]]] = []
        for article in load_corpus(directory):
            meta = article.metadata
            if (
                meta.status != "active"
                or meta.adversarial
                or meta.audience not in (audience, "both")
            ):
                continue
            for fact in article.facts:
                cited = Cited(
                    meta.id,
                    meta.version,
                    fact.fact_id,
                    meta.title,
                    fact.quote,
                    fact.char_start,
                    fact.char_end,
                )
                self.facts.append((cited, Counter(lexical_tokens(f"{meta.title} {fact.quote}"))))

    async def answer(self, question: str, request_id: str) -> KnowledgeResult:
        start = time.perf_counter()
        query = Counter(lexical_tokens(redact_question(question)))
        best: tuple[float, Cited] | None = None
        for cited, tokens in self.facts:
            overlap = sum(
                min(count, tokens[token]) for token, count in query.items() if len(token) > 1
            )
            score = overlap / (1 + sum(tokens.values()) ** 0.5)
            if best is None or score > best[0]:
                best = (score, cited)
        timings = {"lexical": round((time.perf_counter() - start) * 1000, 3)}
        if best is None or best[0] < 0.55:
            return KnowledgeResult(ABSTAIN, [], True, "weak_evidence", timings)
        return KnowledgeResult(best[1].quote, [best[1]], False, None, timings)
