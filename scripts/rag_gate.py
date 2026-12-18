"""Reproduce the dev retrieval regression gate against a real Qdrant server."""

import argparse
import asyncio
import gzip
import json
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx

from support_api.rag.corpus import DATA, chunk_articles, load_corpus, normalize, stable_hash
from support_api.rag.evaluation import evaluate_retrieval, fingerprints, load_questions, summarize
from support_api.rag.settings import RagSettings
from support_api.rag.store import ModelsClient, Qdrant, Retriever, ingest, model_lock

FIXTURE = DATA / "eval" / "ci-e5.json.gz"
MARGIN = 0.02


class FixtureModel(ModelsClient):
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    async def embed(self, model: Any, kind: Any, texts: list[str]) -> tuple[list[list[float]], int]:
        if model != "e5":
            raise ValueError("the dev fixture contains E5 vectors only")
        return [self.data[kind][stable_hash(text)] for text in texts], 0


async def run(capture: bool, degraded: bool) -> int:
    cfg = RagSettings.from_env()
    articles = load_corpus()
    # Hash only the dev split here. The CI gate does not read holdout labels.
    hashes = fingerprints(articles)
    identity = {key: hashes[key] for key in ("corpus", "dev")}
    identity["model"] = model_lock()["e5"]["revision"]
    dataset = load_questions("dev", articles)
    questions = [
        q
        for q in dataset
        if q.answerable and (q.type in {"multi_hop", "typo", "finglish"} or int(q.qid[1:]) % 5 == 0)
    ]
    identity["qids"] = stable_hash([q.qid for q in questions])
    async with (
        httpx.AsyncClient(base_url=cfg.qdrant_url, timeout=15, trust_env=False) as qhttp,
        httpx.AsyncClient(base_url=cfg.model_url, timeout=75, trust_env=False) as mhttp,
    ):
        model = ModelsClient(mhttp, "embedding")
        if capture:
            data: dict[str, Any] = {"identity": identity, "query": {}, "passage": {}}
            inputs = {
                "query": list(
                    {normalize(q.question) for q in questions} | {"راهنمای پشتیبانی رهرو"}
                ),
                "passage": list({chunk.passage for chunk in chunk_articles(articles, "fixed")}),
            }
            for kind, texts in inputs.items():
                indexed = sorted(texts)
                for start in range(0, len(indexed), 12):
                    batch = indexed[start : start + 12]
                    vectors, truncated = await model.embed("e5", kind, batch)
                    if truncated:
                        raise ValueError("CI vectors cannot be truncated")
                    data[kind].update(
                        {
                            stable_hash(text): vector
                            for text, vector in zip(batch, vectors, strict=True)
                        }
                    )
        else:
            with gzip.open(FIXTURE, "rt", encoding="utf-8") as file:
                data = json.load(file)
            if identity != data["identity"]:
                raise ValueError(
                    "dev fixture hashes differ. Review the data change and regenerate explicitly."
                )

        model = FixtureModel(data)
        db = Qdrant(qhttp, "qdrant")
        alias = f"ci_{uuid.uuid4().hex[:8]}"
        collection = None
        try:
            with tempfile.TemporaryDirectory() as cache:
                result = await ingest(db, model, articles, "e5", "fixed", alias, Path(cache))
                collection = result["collection"]
            rows = await evaluate_retrieval(
                Retriever(db, model, alias, "e5"),
                questions,
                "hybrid",
                1 if degraded else 16,
            )
            metrics = {key: summarize(rows)[key] for key in ("n", "recall_at_5", "mrr_at_10")}
        finally:
            if await db.resolve(alias):
                await db.request(
                    "POST",
                    "collections/aliases",
                    {"actions": [{"delete_alias": {"alias_name": alias}}]},
                )
            if collection:
                await db.request("DELETE", f"collections/{collection}")
    if capture:
        data["baseline"] = metrics
        FIXTURE.write_bytes(
            gzip.compress(json.dumps(data, sort_keys=True, separators=(",", ":")).encode(), mtime=0)
        )
    print(
        json.dumps(
            {
                "observed": metrics,
                "baseline": data["baseline"],
                "tolerance": MARGIN,
                "degraded": degraded,
            },
            indent=2,
        )
    )
    return int(
        any(metrics[key] + MARGIN < data["baseline"][key] for key in ("recall_at_5", "mrr_at_10"))
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--capture", action="store_true")
    group.add_argument("--degrade", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.capture, args.degrade)))
