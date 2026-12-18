"""CPU model service. Model weights are mounted from a verified local cache."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, Literal

import anyio
import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field
from tokenizers import Tokenizer

Encoder = Literal["e5", "minilm"]
Text = str


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Encoder
    kind: Literal["query", "passage"]
    texts: list[Text] = Field(min_length=1, max_length=64)


class RerankRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["bge", "e5_interaction"] = "bge"
    query: str = Field(min_length=1, max_length=4000)
    passages: list[Text] = Field(min_length=1, max_length=32)


class Model:
    def __init__(self, path: Path, threads: int, length: int) -> None:
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        pad = "<pad>" if self.tokenizer.token_to_id("<pad>") is not None else "[PAD]"
        pad_id = self.tokenizer.token_to_id(pad)
        if pad_id is None:
            raise ValueError(f"model has no padding token: {path.name}")
        self.tokenizer.enable_padding(pad_id=pad_id, pad_token=pad)
        self.tokenizer.enable_truncation(max_length=length)
        self.inputs = {item.name for item in self.session.get_inputs()}

    def predict(
        self,
        batch: list[str] | list[tuple[str, str]],
    ) -> tuple[Any, Any, int]:
        if any(
            len(part) > 6000
            for item in batch
            for part in ((item,) if isinstance(item, str) else item)
        ):
            raise ValueError("model input too long")
        encoded = self.tokenizer.encode_batch(batch)
        masks = np.asarray([item.attention_mask for item in encoded], dtype=np.int64)
        inputs = {
            "input_ids": np.asarray([item.ids for item in encoded], dtype=np.int64),
            "attention_mask": masks,
        }
        if "token_type_ids" in self.inputs:
            inputs["token_type_ids"] = np.asarray(
                [item.type_ids for item in encoded], dtype=np.int64
            )
        output = self.session.run(
            None, {key: value for key, value in inputs.items() if key in self.inputs}
        )[0]
        return output, masks, sum(bool(item.overflowing) for item in encoded)


class Models:
    def __init__(self, directory: Path) -> None:
        self.path = directory
        self.threads = int(os.getenv("RAG_ORT_THREADS", "4"))
        self.instances: dict[str, Model] = {}

    def get(self, name: str) -> Model:
        if name not in self.instances:
            self.instances[name] = Model(self.path / name, self.threads, 256)
        return self.instances[name]

    def embed(self, body: EmbedRequest) -> dict[str, object]:
        texts = [f"{body.kind}: {text}" if body.model == "e5" else text for text in body.texts]
        output, masks, truncated = self.get(body.model).predict(texts)
        mask = masks[:, :, None]
        vectors = (output * mask).sum(axis=1) / mask.sum(axis=1).clip(min=1)
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-12)
        return {"vectors": vectors.tolist(), "truncated": truncated}

    def rerank(self, body: RerankRequest) -> dict[str, object]:
        if body.model == "e5_interaction":
            model = self.get("e5")
            output, masks, truncated = model.predict(
                ["query: " + body.query, *["passage: " + p for p in body.passages]],
            )
            vectors = output / np.linalg.norm(output, axis=2, keepdims=True).clip(min=1e-12)
            roles = ["query:", *["passage:"] * len(body.passages)]
            tokens = [
                row[
                    1 + len(model.tokenizer.encode(role, add_special_tokens=False).ids) : int(
                        mask.sum()
                    )
                    - 1
                ]
                for row, mask, role in zip(vectors, masks, roles, strict=True)
            ]
            query, *passages = tokens
            scores = [
                float((query @ passage.T).max(axis=1).mean())
                if len(query) and len(passage)
                else 0.0
                for passage in passages
            ]
            return {"scores": scores, "truncated": truncated}
        logits, _, truncated = self.get("bge").predict(
            [(body.query, text) for text in body.passages]
        )
        if logits.shape != (len(body.passages), 1):
            raise ValueError(f"unexpected reranker shape {logits.shape}")
        return {"scores": logits[:, 0].tolist(), "truncated": truncated}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.models = Models(Path(os.getenv("RAG_MODEL_DIR", ".models")))
    # One model batch at a time avoids oversubscribing the CPU and concurrent lazy loads.
    app.state.limiter = anyio.CapacityLimiter(1)
    yield


app = FastAPI(title="Rahro Inference", lifespan=lifespan)


@app.get("/readyz")
async def ready(request: Request) -> dict[str, bool]:
    path: Path = request.app.state.models.path
    return {
        name: all((path / name / file).is_file() for file in ("model.onnx", "tokenizer.json"))
        for name in ("e5", "minilm", "bge")
    }


@app.post("/embed")
async def embed(body: EmbedRequest, request: Request) -> dict[str, object]:
    models: Models = request.app.state.models
    return await anyio.to_thread.run_sync(
        partial(models.embed, body), limiter=request.app.state.limiter
    )


@app.post("/rerank")
async def rerank(body: RerankRequest, request: Request) -> dict[str, object]:
    models: Models = request.app.state.models
    return await anyio.to_thread.run_sync(
        partial(models.rerank, body), limiter=request.app.state.limiter
    )
