"""Opt-in contract tests using the real Qdrant and inference services."""

import os
import uuid

import httpx
import pytest

from support_api.rag.corpus import load_corpus, read_article
from support_api.rag.settings import RagSettings
from support_api.rag.store import ModelsClient, Qdrant, Retriever, ingest

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(os.getenv("RAG_LIVE") != "1", reason="requires RAG services"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_real_qdrant_ingestion_update_deletion_and_filters(tmp_path):
    settings = RagSettings.from_env()
    articles = load_corpus()
    subset = [a for a in articles if a.metadata.id in {"cancel-window", "driver-payday", "receipt"}]
    key = f"qa_{uuid.uuid4().hex[:8]}"
    cache = tmp_path / "vectors"
    async with (
        httpx.AsyncClient(base_url=settings.qdrant_url, timeout=10, trust_env=False) as http_q,
        httpx.AsyncClient(base_url=settings.model_url, timeout=50, trust_env=False) as http_m,
    ):
        q = Qdrant(http_q, "qdrant")
        models = ModelsClient(http_m, "embedding")
        names = []
        try:
            first = await ingest(q, models, subset, "e5", "fixed", key, cache)
            names.append(first["collection"])
            again = await ingest(q, models, subset, "e5", "fixed", key, cache)
            assert first["published"] and not again["published"]
            assert again["collection"] == first["collection"] and again["chunks"] == first["chunks"]
            retriever = Retriever(q, models, key, "e5", settings.serving.reranker)
            for mode in ("dense", "hybrid", "rerank"):
                lookup = await retriever.retrieve(
                    "روز واریز تسویهٔ راننده و لغو سفر", "passenger", mode, 10
                )
                assert lookup.hits
                assert {h.chunk.doc_id for h in lookup.hits} <= {"cancel-window", "receipt"}
                assert {h.chunk.version for h in lookup.hits} == {2}
            driver = await retriever.retrieve(
                "تسویهٔ هفتگی درآمد رانندگان چه روزی است؟", "driver", "hybrid", 10
            )
            assert driver.hits[0].chunk.doc_id == "driver-payday"

            old = next(
                a for a in subset if a.metadata.id == "cancel-window" and a.metadata.version == 2
            )
            new_quote = "لغو سفر تا چهار دقیقه پس از تخصیص راننده رایگان است."
            old_quote = old.facts[0].quote
            updated = old.metadata.model_copy(
                update={"version": 3, "facts": {"cancel-window": new_quote}}
            )
            new_path = tmp_path / "new.md"
            new_path.write_text(
                f"---\n{updated.model_dump_json()}\n---\n{old.body.replace(old_quote, new_quote)}",
                encoding="utf-8",
            )
            without_receipt = [
                a
                for a in subset
                if a.metadata.id == "driver-payday"
                or (a.metadata.id == "cancel-window" and a.metadata.status == "superseded")
            ]
            advanced = await ingest(
                q, models, [*without_receipt, read_article(new_path)], "e5", "fixed", key, cache
            )
            names.append(advanced["collection"])
            assert advanced["published"] and advanced["collection"] != first["collection"]
            fresh = await retriever.retrieve(
                "لغو رایگان سفر تا چند دقیقه است؟", "passenger", "hybrid", 10
            )
            assert {h.chunk.doc_id for h in fresh.hits} == {"cancel-window"}
            assert {h.chunk.version for h in fresh.hits} == {3}
            assert any(f.quote == new_quote for h in fresh.hits for f in h.chunk.facts)
        finally:
            if await q.resolve(key):
                await q.request(
                    "POST",
                    "collections/aliases",
                    {"actions": [{"delete_alias": {"alias_name": key}}]},
                )
            for name in names:
                await q.request("DELETE", f"collections/{name}")


async def test_real_chat_stream_and_abstention():
    url = os.getenv("RAG_CHAT_URL", "http://127.0.0.1:8000")
    key = os.getenv("CHAT_KEY", "rahro-local-chat")
    async with httpx.AsyncClient(base_url=url, timeout=80, trust_env=False) as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.get("/readyz")).status_code == 200
        assert (await client.post("/chat", json={"message": "لغو"})).status_code == 401
        for text, expected in [
            ("لغو سفر تا چند دقیقه پس از تخصیص راننده رایگان است؟", "cancel-window"),
            ("تعرفهٔ لباس فضانوردی برای سفر بین‌سیاره‌ای چیست؟", None),
        ]:
            response = await client.post(
                "/chat", headers={"Authorization": f"Bearer {key}"}, json={"message": text}
            )
            response.raise_for_status()
            import json

            events = dict(
                (name.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
                for frame in response.text.strip().split("\n\n")
                for name, data in [frame.split("\n", 1)]
            )
            assert events["meta"]["trace_id"] == response.headers["x-request-id"]
            assert events["meta"]["mode"] == "rag" and "error" not in events
            assert events["done"]["abstain"] is (expected is None)
            if expected:
                assert expected in {item["fact_id"] for item in events["citations"]["items"]}
                assert all(
                    item["quote"] in events["token"]["delta"]
                    for item in events["citations"]["items"]
                )
            else:
                assert not events["citations"]["items"]
        metrics = (await client.get("/metrics")).text
        assert 'rahro_rag_chat_total{outcome="answered"}' in metrics
        assert 'rahro_rag_stage_seconds_bucket{stage="rerank",le="+Inf"}' in metrics
