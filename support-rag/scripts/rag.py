"""Ingest the Persian knowledge base and reproduce phase two evaluations."""

import argparse
import asyncio
import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any

import httpx

from support_api.gateway_client import GatewayClient
from support_api.rag.corpus import load_corpus
from support_api.rag.evaluation import (
    bootstrap_delta,
    evaluate_answers,
    evaluate_retrieval,
    fingerprints,
    load_questions,
    review_sheet,
    select_threshold,
    summarize,
    summarize_answers,
    validate_disjoint,
    write_json,
    write_rows,
)
from support_api.rag.settings import RagSettings, ServingConfig
from support_api.rag.store import ModelsClient, Qdrant, Retriever, ingest, model_lock

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache/rag/vectors"
DENSE_EXPERIMENTS = {
    "A": ServingConfig(encoder="e5", strategy="fixed", mode="dense", alias="kb_eval_a"),
    "B": ServingConfig(encoder="e5", strategy="heading", mode="dense", alias="kb_eval_b"),
    "C": ServingConfig(encoder="minilm", strategy="heading", mode="dense", alias="kb_eval_c"),
}
BASELINE = DENSE_EXPERIMENTS["A"]
SELECTION_RULE = (
    "Choose best dense setup by dev Recall@5 then lower p95. D adds Qdrant BM25+RRF. "
    "E reranks the identical D shortlist. Compare pure reranking with three positive rank blends "
    "on dev. Select by Recall@5, then MRR@10, then the smaller reranker weight. "
    "Set evidence threshold on dev, balancing correct first evidence and rejection of unanswerable cases."
)


def source_revision() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


async def run(args: argparse.Namespace) -> None:
    settings = RagSettings.from_env()
    articles = load_corpus()
    async with (
        httpx.AsyncClient(
            base_url=settings.qdrant_url.rstrip("/") + "/", timeout=15, trust_env=False
        ) as qhttp,
        httpx.AsyncClient(
            base_url=settings.model_url.rstrip("/") + "/", timeout=75, trust_env=False
        ) as mhttp,
    ):
        db, models = Qdrant(qhttp, "qdrant"), ModelsClient(mhttp, "embedding")

        async def index(config: ServingConfig) -> dict[str, object]:
            return await ingest(
                db, models, articles, config.encoder, config.strategy, config.alias, CACHE
            )

        def retriever(config: ServingConfig) -> Retriever:
            return Retriever(
                db, models, config.alias, config.encoder, config.reranker, config.rerank_weight
            )

        if args.command == "ingest":
            result = await index(settings.serving)
            print(json.dumps(result, indent=2))
            if args.output:
                write_json(args.output, result)
            return

        qdrant_info = await db.request("GET", "")
        identity = {
            "source_revision": source_revision(),
            "dataset_sha256": fingerprints(articles),
            "model_lock": model_lock(),
            "host": platform.platform(),
            "qdrant": qdrant_info.get("version"),
            "selection_rule": SELECTION_RULE,
            "inference_profile": os.getenv(
                "RAG_EVAL_PROFILE", "local CPU, warm sessions, sequential queries"
            ),
        }

        async def evaluate(
            name: str,
            config: ServingConfig,
            split_items: list[Any],
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            print(
                f"Evaluating {name}: {config.encoder}/{config.strategy}/{config.mode}", flush=True
            )
            indexed = await index(config)
            rows = await evaluate_retrieval(
                retriever(config), split_items, config.mode, config.candidate_limit
            )
            write_rows(args.output / f"{name}.jsonl", rows)
            metrics = {"config": config.model_dump(), "index": indexed, **summarize(rows)}
            print(
                f"{name} recall@5={metrics['recall_at_5']} p95_ms={metrics['latency_ms']['total']['p95']}",
                flush=True,
            )
            return rows, metrics

        if args.command == "encoder-dev":
            dev = load_questions("dev", articles)
            runs = {}
            for name in ("B", "C"):
                _, runs[name] = await evaluate(name, DENSE_EXPERIMENTS[name], dev)
            write_json(args.output / "metrics.json", {**identity, "runs": runs})
            return

        if args.command == "dev":
            dev = load_questions("dev", articles)
            runs = {}
            for name, config in DENSE_EXPERIMENTS.items():
                if name == "C" and args.without_second_encoder:
                    continue
                _, runs[name] = await evaluate(name, config, dev)
            dense = max(
                runs, key=lambda n: (runs[n]["recall_at_5"], -runs[n]["latency_ms"]["total"]["p95"])
            )
            chosen = DENSE_EXPERIMENTS[dense]
            _, runs["D"] = await evaluate("D", chosen.model_copy(update={"mode": "hybrid"}), dev)
            rerank = chosen.model_copy(update={"mode": "rerank", "reranker": args.reranker})
            reranking_runs = {"E": (rerank, *await evaluate("E", rerank, dev))}
            for weight in (0.2, 0.35, 0.6):
                name = f"E{int(weight * 100)}"
                blended = rerank.model_copy(update={"rerank_weight": weight})
                reranking_runs[name] = (blended, *await evaluate(name, blended, dev))
            runs.update({name: metrics for name, (_, _, metrics) in reranking_runs.items()})
            selected_name = max(
                reranking_runs,
                key=lambda name: (
                    runs[name]["recall_at_5"],
                    runs[name]["mrr_at_10"],
                    -reranking_runs[name][0].rerank_weight,
                ),
            )
            rerank, rows, _ = reranking_runs[selected_name]
            threshold, calibration = select_threshold(rows)
            serving = rerank.model_copy(update={"threshold": threshold, "alias": "kb_live"})
            write_json(args.output / "metrics.json", {**identity, "runs": runs})
            write_json(
                args.output / "selection.json",
                {
                    **identity,
                    "dense_winner": dense,
                    "rerank_winner": selected_name,
                    "serving": serving.model_dump(),
                    "calibration": calibration,
                },
            )
            print(f"Locked serving config: {serving.model_dump_json()}")
            return

        locked = json.loads(args.lock.read_text(encoding="utf-8"))
        if (
            locked["dataset_sha256"] != identity["dataset_sha256"]
            or locked["model_lock"] != identity["model_lock"]
        ):
            raise ValueError("the corpus, split or models changed after configuration selection")
        selected = ServingConfig.model_validate(locked["serving"])
        questions = load_questions("test", articles)
        validate_disjoint(load_questions("dev", articles), questions)

        if args.command == "test":
            a, basic = await evaluate("A", BASELINE, questions)
            e, improved = await evaluate("E", selected, questions)
            write_json(
                args.output / "metrics.json",
                {
                    **identity,
                    "selected": selected.model_dump(),
                    "runs": {"A": basic, "E": improved},
                    "paired_bootstrap": bootstrap_delta(a, e),
                },
            )
            return

        await index(selected)
        base = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/") + "/"
        token = os.getenv("GATEWAY_KEY", "rahro-local-gateway")
        async with httpx.AsyncClient(
            base_url=base,
            headers={"Authorization": f"Bearer {token}"},
            timeout=65,
            trust_env=False,
        ) as http:
            gateway = GatewayClient(http, os.getenv("LLM_MODEL", "support-default"), 65)
            rows = await evaluate_answers(
                retriever(selected), gateway, questions, selected, args.generation
            )
        write_rows(args.output / "answers.jsonl", rows)
        write_json(
            args.output / "metrics.json",
            {
                **identity,
                "serving": selected.model_dump(),
                "method": args.generation,
                **summarize_answers(rows),
            },
        )
        review_sheet(args.output / "review.csv", rows)
        print(json.dumps(summarize_answers(rows), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("ingest").add_argument("--output", type=Path)
    sub.add_parser("encoder-dev").add_argument("--output", required=True, type=Path)
    dev_parser = sub.add_parser("dev")
    dev_parser.add_argument("--output", required=True, type=Path)
    dev_parser.add_argument("--reranker", choices=["bge", "e5_interaction"], default="bge")
    dev_parser.add_argument("--without-second-encoder", action="store_true")
    for action in ("test", "answers"):
        command = sub.add_parser(action)
        command.add_argument("--lock", required=True, type=Path)
        command.add_argument("--output", required=True, type=Path)
        if action == "answers":
            command.add_argument(
                "--generation", choices=["selector", "extractive"], default="selector"
            )
    asyncio.run(run(parser.parse_args()))
