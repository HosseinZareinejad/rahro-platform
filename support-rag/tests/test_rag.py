import json
from dataclasses import replace

import httpx
import pytest

from support_api.gateway_client import GatewayDraft
from support_api.rag.answer import evidence_candidates, generate, redact_question
from support_api.rag.corpus import (
    chunk_articles,
    feature,
    lexical_tokens,
    load_corpus,
    normalize,
    sparse_vector,
)
from support_api.rag.evaluation import gains, load_questions, relevant, validate_disjoint
from support_api.rag.store import Hit, Qdrant, RagUnavailable, Retrieval, visibility

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def corpus():
    return load_corpus()


def test_persian_normalization_and_bm25():
    assert normalize("  كِيف‌پول ۱۲٬٣٤۵ ريـال،  OTP؟ ") == "کیف پول 12345 ریال, otp?"
    assert lexical_tokens("کیف‌پول، شمارهٔ ۱۲") == ["کیف", "پول", "شماره", "12"]
    assert normalize("safar ro cancel kon") == "safar ro cancel kon"
    assert "09121234567" not in redact_question("شمارهٔ من ۰۹۱۲۱۲۳۴۵۶۷ است")
    vectors = sparse_vector("کیف کیف پول", 3)
    weights = dict(zip(vectors["indices"], vectors["values"], strict=True))
    assert weights[feature("کیف")] == pytest.approx(1.375)
    assert weights[feature("پول")] == pytest.approx(1)
    assert sparse_vector("پول پول")["values"] == [1]


def test_corpus_and_locked_splits(corpus):
    dev = load_questions("dev", corpus)
    test = load_questions("test", corpus)
    validate_disjoint(dev, test)
    assert len(dev) == len(test) == 50
    for strategy in ("fixed", "heading"):
        chunks = chunk_articles(corpus, strategy)
        originals = {(a.metadata.id, a.metadata.version): a.body for a in corpus}
        assert len({c.chunk_id for c in chunks}) == len(chunks)
        assert chunks == chunk_articles(corpus, strategy)
        assert {f.fact_id for c in chunks if c.status == "active" for f in c.facts} == {
            f.fact_id for a in corpus if a.metadata.status == "active" for f in a.facts
        }
        for chunk in chunks:
            doc = originals[chunk.doc_id, chunk.version]
            assert chunk.text == doc[chunk.char_start : chunk.char_end]
            for f in chunk.facts:
                assert f.quote == doc[f.char_start : f.char_end]


def test_conflicting_active_versions_rejected(corpus, tmp_path):
    original = next(
        a for a in corpus if a.metadata.id == "cancel-window" and a.metadata.version == 2
    )
    for version in (2, 3):
        source = original.metadata.model_copy(update={"version": version}).model_dump_json()
        (tmp_path / f"policy-{version}.md").write_text(
            f"---\n{source}\n---\n{original.body}", encoding="utf-8"
        )
    with pytest.raises(ValueError, match="conflicting active"):
        load_corpus(tmp_path)


def test_multihop_recall_does_not_count_duplicate_fact(corpus):
    question = next(q for q in load_questions("dev", corpus) if q.type == "multi_hop")
    chunks = chunk_articles(corpus, "heading")
    first, second = [
        next(c for c in chunks if any(relevant(c, gold, strict=True) for _ in c.facts))
        for gold in question.gold
    ]
    stale = first.model_copy(update={"version": 999})
    assert gains(question, [stale, first, first]) == {
        "recall_at_5": 0.5,
        "recall_at_10": 0.5,
        "strict_recall_at_5": 0.5,
        "hit_at_5": 1.0,
        "all_facts_at_5": 0.0,
        "mrr_at_10": 0.5,
    }
    assert gains(question, [stale, first, second])["all_facts_at_5"] == 1


async def test_rrf_filters_both_branches_and_checks_payload(corpus):
    chunk = next(
        c
        for c in chunk_articles(corpus, "fixed")
        if c.doc_id == "cancel-window" and c.status == "active"
    )

    def upstream(request):
        payload = json.loads(request.content)
        assert request.url.path == "/collections/kb_live/points/query"
        assert payload["query"] == {"fusion": "rrf"}
        assert all(branch["filter"] == visibility("passenger") for branch in payload["prefetch"])
        return httpx.Response(
            200,
            json={
                "result": {
                    "points": [
                        {
                            "payload": chunk.model_copy(update={"audience": "driver"}).model_dump(
                                mode="json"
                            ),
                            "score": 1,
                        }
                    ]
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="http://qdrant", transport=httpx.MockTransport(upstream)
    ) as client:
        db = Qdrant(client, "qdrant")
        with pytest.raises(RagUnavailable):
            await db.search("kb_live", [0.01] * 384, "لغو سفر", "passenger", "hybrid", 16)


class Selector:
    def __init__(self, draft):
        self.content = draft

    async def draft(self, system, prompt, request_id, **kwargs):
        assert "evidence" in json.loads(prompt)
        assert "09121234567" not in prompt
        assert kwargs["response_format"]["type"] == "json_schema"
        return GatewayDraft(self.content, "local")


@pytest.mark.parametrize(
    ("draft", "reason"),
    [
        ('{"picks":[100]}', "invalid_selection"),
        ('{"picks":[1,1]}', "invalid_selection"),
        ('{"picks":[true]}', "invalid_selection"),
        ('{"picks":[1],"answer":"invented amount"}', "invalid_selection"),
        ('{"picks":[]}', "no_supported_selection"),
    ],
)
async def test_selector_rejects_bad_draft(corpus, draft, reason):
    chunk = next(
        c
        for c in chunk_articles(corpus, "fixed")
        if c.doc_id == "cancel-window" and c.status == "active"
    )
    lookup = Retrieval([Hit(chunk, 2, 0.7)], {}, 0)
    answer = await generate(Selector(draft), "لغو سفر ۰۹۱۲۱۲۳۴۵۶۷", lookup, "trace", 0, "selector")
    assert answer.abstain and answer.abstain_reason == reason
    assert not answer.citations and "invented" not in answer.answer


async def test_grounded_answer_needs_verbatim_current_evidence(corpus):
    chunk = next(
        c
        for c in chunk_articles(corpus, "fixed")
        if c.doc_id == "cancel-window" and c.status == "active"
    )
    lookup = Retrieval([Hit(chunk, 2, 0.7)], {}, 0)
    answer = await generate(Selector('{"picks":[1]}'), "پنجره لغو", lookup, "trace", 0, "selector")
    assert answer.answer == chunk.facts[0].quote and answer.citations[0].version == 2
    weak = await generate(None, "پنجره لغو", lookup, "trace", 5, "selector")
    assert weak.abstain_reason == "weak_evidence"
    bad = replace(lookup, hits=[Hit(chunk.model_copy(update={"text": "unsupported"}), 2, 1)])
    assert evidence_candidates(bad) == []
