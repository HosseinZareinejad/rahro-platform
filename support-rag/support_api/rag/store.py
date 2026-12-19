import json
import math
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any, Literal

import anyio
import httpx
from pydantic import ValidationError

from .corpus import (
    CHUNK_VERSION,
    DATA,
    NORMALIZER_VERSION,
    Article,
    Audience,
    Chunk,
    Strategy,
    chunk_articles,
    corpus_hash,
    lexical_tokens,
    normalize,
    sparse_vector,
    stable_hash,
    validate_feature_hashes,
)

Encoder = Literal["e5", "minilm"]
Mode = Literal["dense", "hybrid", "rerank"]
Reranker = Literal["bge", "e5_interaction"]
ALIAS = re.compile(r"[a-z][a-z0-9_]{0,40}")
INDEX_VERSION = "named-bm25-idf-v1"


class RagUnavailable(Exception):
    def __init__(self, component: str) -> None:
        self.component = component
        super().__init__(component)


class Remote:
    def __init__(self, http: httpx.AsyncClient, component: str) -> None:
        self.http = http
        self.component = component

    async def request(self, method: str, path: str, body: object = None) -> Any:
        try:
            response = await self.http.request(method, path, json=body)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RagUnavailable(self.component) from exc


class ModelsClient(Remote):
    async def embed(
        self,
        model: Encoder,
        kind: Literal["query", "passage"],
        texts: list[str],
    ) -> tuple[list[list[float]], int]:
        data = await self.request("POST", "embed", {"model": model, "kind": kind, "texts": texts})
        try:
            vectors = data["vectors"]
            if len(vectors) != len(texts) or any(
                len(row) != 384 or not all(math.isfinite(x) for x in row) for row in vectors
            ):
                raise ValueError("invalid embeddings")
            return [[float(x) for x in row] for row in vectors], int(data["truncated"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RagUnavailable("embedding") from exc

    async def rerank(
        self, query: str, passages: list[str], model: Reranker
    ) -> tuple[list[float], int]:
        data = await self.request(
            "POST", "rerank", {"query": query, "passages": passages, "model": model}
        )
        try:
            scores = [float(x) for x in data["scores"]]
            if len(scores) != len(passages) or not all(math.isfinite(x) for x in scores):
                raise ValueError("invalid scores")
            return scores, int(data["truncated"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RagUnavailable("reranking") from exc

    async def ready(self, encoder: Encoder, reranker: Reranker) -> bool:
        data = await self.request("GET", "readyz")
        rank_artifact = "bge" if reranker == "bge" else "e5"
        return (
            isinstance(data, dict) and data.get(encoder) is True and data.get(rank_artifact) is True
        )


def visibility(audience: Audience) -> dict[str, Any]:
    return {
        "must": [
            {"key": "status", "match": {"value": "active"}},
            {"key": "audience", "match": {"any": sorted({audience, "both"})}},
        ],
        "must_not": [{"key": "adversarial", "match": {"value": True}}],
    }


@dataclass(frozen=True)
class Hit:
    chunk: Chunk
    score: float
    retrieval_score: float


class Qdrant(Remote):
    async def resolve(self, alias: str) -> str | None:
        if not ALIAS.fullmatch(alias):
            raise ValueError("invalid collection alias")
        result = await self.request("GET", "aliases")
        try:
            return next(
                (
                    row["collection_name"]
                    for row in result["result"]["aliases"]
                    if row["alias_name"] == alias
                ),
                None,
            )
        except (KeyError, TypeError) as exc:
            raise RagUnavailable("qdrant") from exc

    async def search(
        self,
        collection: str,
        dense: list[float],
        text: str,
        audience: Audience,
        mode: Mode,
        limit: int,
    ) -> list[Hit]:
        filter_ = visibility(audience)
        sparse = sparse_vector(text)
        body: dict[str, Any] = {"limit": limit, "with_payload": True, "filter": filter_}
        if mode == "dense" or not sparse["indices"]:
            body.update(query=dense, using="dense", params={"exact": True})
        else:
            body.update(
                prefetch=[
                    {
                        "query": dense,
                        "using": "dense",
                        "limit": limit,
                        "filter": filter_,
                        "params": {"exact": True},
                    },
                    {"query": sparse, "using": "sparse", "limit": limit, "filter": filter_},
                ],
                query={"fusion": "rrf"},
            )
        result = await self.request("POST", f"collections/{collection}/points/query", body)
        try:
            hits = []
            for point in result["result"]["points"]:
                chunk = Chunk.model_validate(point["payload"])
                score = float(point["score"])
                if (
                    not math.isfinite(score)
                    or chunk.status != "active"
                    or chunk.adversarial
                    or chunk.audience not in {audience, "both"}
                ):
                    raise ValueError("invalid or out-of-scope search result")
                hits.append(Hit(chunk, score, score))
            return hits
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise RagUnavailable("qdrant") from exc


@dataclass(frozen=True)
class Retrieval:
    hits: list[Hit]
    timings_ms: dict[str, float]
    truncated: int


class Retriever:
    def __init__(
        self,
        db: Qdrant,
        models: ModelsClient,
        alias: str,
        encoder: Encoder,
        reranker: Reranker = "bge",
        rerank_weight: float = 1.0,
    ) -> None:
        self.db = db
        self.models = models
        self.alias = alias
        self.encoder = encoder
        self.reranker = reranker
        self.rerank_weight = rerank_weight

    async def retrieve(
        self,
        question: str,
        audience: Audience = "passenger",
        mode: Mode = "rerank",
        limit: int = 16,
    ) -> Retrieval:
        if not 1 <= limit <= 32:
            raise ValueError("retrieval limit must be between 1 and 32")
        timings: dict[str, float] = {}
        start = time.perf_counter()
        query = normalize(question)
        if not lexical_tokens(query):
            return Retrieval([], {}, 0)
        vectors, truncated = await self.models.embed(self.encoder, "query", [query])
        timings["embed"] = (time.perf_counter() - start) * 1000
        start = time.perf_counter()
        hits = await self.db.search(self.alias, vectors[0], query, audience, mode, limit)
        timings["qdrant"] = (time.perf_counter() - start) * 1000
        if mode == "rerank" and hits:
            start = time.perf_counter()
            scores, count = await self.models.rerank(
                query, [hit.chunk.passage for hit in hits], self.reranker
            )
            truncated += count
            initial_order = {hit.chunk.chunk_id: rank for rank, hit in enumerate(hits, 1)}
            hits = [
                Hit(hit.chunk, score, hit.retrieval_score)
                for hit, score in zip(hits, scores, strict=True)
            ]
            hits.sort(key=lambda hit: (-hit.score, -hit.retrieval_score, hit.chunk.chunk_id))
            if self.rerank_weight < 1:
                rescored = [
                    (
                        self.rerank_weight / (10 + rank)
                        + (1 - self.rerank_weight) / (10 + initial_order[hit.chunk.chunk_id]),
                        rank,
                        hit,
                    )
                    for rank, hit in enumerate(hits, 1)
                ]
                hits = [entry[2] for entry in sorted(rescored, key=lambda x: (-x[0], x[1]))]
            timings["rerank"] = (time.perf_counter() - start) * 1000
        return Retrieval(hits, {name: round(ms, 3) for name, ms in timings.items()}, truncated)


def model_lock() -> dict[str, Any]:
    result: dict[str, Any] = json.loads((DATA / "model-lock.json").read_text(encoding="utf-8"))
    return result


def cache_key(model: Encoder, passage: str) -> str:
    lock = model_lock()[model]
    return stable_hash([lock["revision"], NORMALIZER_VERSION, "passage-mean-l2-256", passage])


def store_vector(path: Path, vector: list[float], truncated: int) -> None:
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8"
    ) as file:
        tmp = Path(file.name)
        json.dump({"vector": vector, "truncated": truncated}, file)
    tmp.replace(path)


async def passage_embeddings(
    models: ModelsClient,
    model: Encoder,
    passages: list[str],
    cache: Path,
) -> tuple[list[list[float]], int]:
    cache.mkdir(parents=True, exist_ok=True)
    vectors: dict[str, list[float]] = {}
    missing: dict[str, str] = {}
    truncations = 0
    ordered = []
    for passage in passages:
        key = cache_key(model, passage)
        ordered.append(key)
        if key in vectors or key in missing:
            continue
        path = cache / f"{key}.json"
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            vector = [float(x) for x in saved["vector"]]
            if len(vector) != 384 or not all(math.isfinite(x) for x in vector):
                raise ValueError("invalid vector cache")
            vectors[key] = vector
            truncations += int(saved["truncated"])
        except (OSError, KeyError, TypeError, ValueError):
            missing[key] = passage
    entries = list(missing.items())
    for offset in range(0, len(entries), 16):
        batch = entries[offset : offset + 16]
        batch_vectors, truncated = await models.embed(model, "passage", [text for _, text in batch])
        if truncated:
            # Keep attribution per passage and never conceal truncation in a cached experiment.
            individual = [await models.embed(model, "passage", [text]) for _, text in batch]
            resolved = [(rows[0], count) for rows, count in individual]
        else:
            resolved = [(vector, 0) for vector in batch_vectors]
        for (key, _), (vector, count) in zip(batch, resolved, strict=True):
            vectors[key] = vector
            truncations += count
            store_vector(cache / f"{key}.json", vector, count)
    return [vectors[key] for key in ordered], truncations


async def ingest(
    db: Qdrant,
    models: ModelsClient,
    articles: list[Article],
    model: Encoder,
    strategy: Strategy,
    alias: str,
    cache: Path,
) -> dict[str, object]:
    chunks = chunk_articles(articles, strategy)
    validate_feature_hashes(chunks)
    fingerprint = stable_hash(
        [
            corpus_hash(articles),
            model_lock()[model],
            model,
            strategy,
            CHUNK_VERSION,
            NORMALIZER_VERSION,
            INDEX_VERSION,
        ]
    )
    prefix = f"{alias}_{fingerprint[:16]}_"
    previous = await db.resolve(alias)
    if previous and previous.startswith(prefix):
        count = await db.request("POST", f"collections/{previous}/points/count", {"exact": True})
        if count["result"]["count"] == len(chunks):
            return index_report(articles, chunks, fingerprint, previous, False, None)
    collection = prefix + uuid.uuid4().hex[:8]
    vectors, truncated = await passage_embeddings(models, model, [c.passage for c in chunks], cache)
    length = max(1.0, mean(len(lexical_tokens(chunk.passage)) for chunk in chunks))
    await db.request(
        "PUT",
        f"collections/{collection}",
        {
            "vectors": {"dense": {"size": 384, "distance": "Cosine"}},
            "sparse_vectors": {"sparse": {"modifier": "idf"}},
        },
    )
    try:
        for field in ("status", "audience", "doc_id", "category", "adversarial"):
            await db.request(
                "PUT",
                f"collections/{collection}/index?wait=true",
                {
                    "field_name": field,
                    "field_schema": "bool" if field == "adversarial" else "keyword",
                },
            )
        for offset in range(0, len(chunks), 32):
            await db.request(
                "PUT",
                f"collections/{collection}/points?wait=true",
                {
                    "points": [
                        {
                            "id": chunk.chunk_id,
                            "vector": {
                                "dense": vectors[index],
                                "sparse": sparse_vector(chunk.passage, length),
                            },
                            "payload": chunk.model_dump(mode="json"),
                        }
                        for index, chunk in enumerate(chunks[offset : offset + 32], start=offset)
                    ]
                },
            )
        count = await db.request("POST", f"collections/{collection}/points/count", {"exact": True})
        if count["result"]["count"] != len(chunks):
            raise RagUnavailable("incomplete_index")
    except BaseException:
        with anyio.move_on_after(3, shield=True):
            try:
                await db.request("DELETE", f"collections/{collection}")
            except RagUnavailable:
                pass
        raise
    # Keep a staged collection if publication fails ambiguously after sending the alias update.
    # Deleting there could delete a valid snapshot that Qdrant already made live.
    actions = [{"delete_alias": {"alias_name": alias}}] if previous else []
    actions.append({"create_alias": {"collection_name": collection, "alias_name": alias}})
    await db.request("POST", "collections/aliases", {"actions": actions})
    return index_report(articles, chunks, fingerprint, collection, True, truncated)


def index_report(
    articles: list[Article],
    chunks: list[Chunk],
    fingerprint: str,
    collection: str,
    changed: bool,
    truncated: int | None,
) -> dict[str, object]:
    sizes = [len(lexical_tokens(chunk.text)) for chunk in chunks]
    return {
        "fingerprint": fingerprint,
        "collection": collection,
        "published": changed,
        "articles": len(articles),
        "chunks": len(chunks),
        "truncated_passages": truncated,
        "chunk_words": {"min": min(sizes), "max": max(sizes), "mean": round(mean(sizes), 2)},
    }
