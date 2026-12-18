"""Verify the common XLM-R tokenizer for the optional encoder comparison."""

import argparse
import hashlib
import os
from pathlib import Path

from tokenizers import Tokenizer
from transformers import XLMRobertaTokenizer

from support_api.rag.corpus import chunk_articles, load_corpus, normalize
from support_api.rag.evaluation import load_questions, write_json
from support_api.rag.store import model_lock

SPM_SHA = "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865"


def verify(path: Path, expected: str) -> str:
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise ValueError(f"{path.name} checksum differs from the model lock")
    return actual


def run(sentencepiece: Path, output: Path, prepare: bool) -> None:
    directory = Path(".models")
    lock = model_lock()
    shared = directory / "e5/tokenizer.json"
    actual = verify(shared, lock["e5"]["files"][1]["sha256"])
    verify(sentencepiece, SPM_SHA)
    fast = Tokenizer.from_file(str(shared))
    slow = XLMRobertaTokenizer(str(sentencepiece))
    articles = load_corpus()
    items = sorted(
        {c.passage for c in chunk_articles(articles, "heading")}
        | {normalize(q.question) for q in load_questions("dev", articles)}
    )
    matches = sum(fast.encode(text).ids == slow.encode(text) for text in items)
    if matches != len(items):
        raise ValueError(f"only {matches} of {len(items)} input sequences matched")
    report = {
        "sentencepiece_sha256": SPM_SHA,
        "tested_inputs": len(items),
        "exact_matches": matches,
        "e5_tokenizer_sha256": actual,
        "minilm_weights_sha256": verify(
            directory / "minilm/model.onnx",
            lock["minilm"]["files"][0]["sha256"],
        ),
    }
    if prepare:
        for name in ("e5", "minilm"):
            target = directory / "encoder-comparison" / name
            target.mkdir(parents=True, exist_ok=True)
            for source in (directory / name / "model.onnx", shared):
                artifact = target / source.name
                if not artifact.exists():
                    os.link(source, artifact)
                elif not os.path.samefile(source, artifact):
                    raise ValueError(f"stale comparison artifact at {artifact}")
    write_json(output, report)
    print(f"Verified the shared tokenizer on all {matches} inputs.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sentencepiece", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    run(args.sentencepiece, args.output, args.prepare)
