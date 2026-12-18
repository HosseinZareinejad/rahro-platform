import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .corpus import DATA, Audience, Strategy
from .store import Encoder, Mode, Reranker


class ServingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    encoder: Encoder = "e5"
    strategy: Strategy = "heading"
    mode: Mode = "rerank"
    reranker: Reranker = "bge"
    rerank_weight: float = Field(default=1.0, gt=0, le=1)
    candidate_limit: int = Field(default=16, ge=10, le=32)
    threshold: float = -3.0
    alias: str = Field(default="kb_live", pattern=r"^[a-z][a-z0-9_]{0,40}$")


class RagSettings(BaseModel):
    qdrant_url: str = "http://127.0.0.1:6333/"
    model_url: str = "http://127.0.0.1:8010/"
    serving: ServingConfig
    generation: Literal["selector", "extractive"] = "extractive"
    audience: Audience = "passenger"

    @classmethod
    def from_env(cls) -> "RagSettings":
        path = Path(os.getenv("RAG_SERVING_CONFIG", str(DATA / "serving.json")))
        return cls.model_validate(
            {
                "qdrant_url": os.getenv("RAG_QDRANT_URL", "http://127.0.0.1:6333/"),
                "model_url": os.getenv("RAG_MODEL_URL", "http://127.0.0.1:8010/"),
                "serving": ServingConfig.model_validate_json(path.read_bytes()),
                "generation": os.getenv("RAG_GENERATION", "extractive"),
                "audience": os.getenv("RAG_AUDIENCE", "passenger"),
            }
        )


def enabled() -> bool:
    return os.getenv("RAG_ENABLED", "0") == "1"
