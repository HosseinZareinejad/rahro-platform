import hashlib
import json
import re
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DATA = Path(__file__).resolve().parents[2] / "data"
Audience = Literal["passenger", "driver", "both"]
Strategy = Literal["fixed", "heading"]
NORMALIZER_VERSION = "fa-nfkc-2"
CHUNK_VERSION = "words-72-16-v1"
WORD = re.compile(r"[^\W_]+")
HEADING = re.compile(r"(?m)^(#{1,6})[ \t]+([^\n]+)$")
TRANS = str.maketrans(
    "يىكأإٱ۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩،؛؟",
    "ییکااا01234567890123456789,;?",
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(TRANS)
    text = text.replace("\u200c", " ").replace("\u200d", " ").replace("ـ", "")
    text = "".join(c for c in text if unicodedata.category(c) not in {"Mn", "Cf"})
    text = re.sub(r"(?<=[0-9])[٬,](?=[0-9]{3}(?:[^0-9]|$))", "", text).replace("٫", ".")
    return " ".join(text.casefold().split())


def lexical_tokens(text: str) -> list[str]:
    return WORD.findall(normalize(text))


class Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    title: str = Field(min_length=1, max_length=160)
    category: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    audience: Audience
    version: int = Field(ge=1)
    status: Literal["active", "superseded"]
    updated_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    facts: dict[str, str] = Field(min_length=1)
    adversarial: bool = False


class Evidence(BaseModel):
    fact_id: str
    quote: str
    char_start: int
    char_end: int


class Chunk(BaseModel):
    chunk_id: str
    doc_id: str
    version: int
    title: str
    category: str
    audience: Audience
    status: Literal["active", "superseded"]
    adversarial: bool
    heading_path: tuple[str, ...]
    char_start: int
    char_end: int
    text: str
    text_normalized: str
    facts: tuple[Evidence, ...]

    @property
    def passage(self) -> str:
        lineage = (
            self.heading_path[1:] if self.heading_path[:1] == (self.title,) else self.heading_path
        )
        prefix = " > ".join((self.title, *lineage))
        return normalize(f"{prefix}\n{self.text}")


@dataclass(frozen=True)
class Article:
    metadata: Metadata
    body: str
    digest: str
    facts: tuple[Evidence, ...]


def read_article(path: Path) -> Article:
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError(f"{path.name}: missing Markdown front matter")
    metadata, separator, body = raw[4:].partition("\n---\n")
    if not separator or not body.strip():
        raise ValueError(f"{path.name}: missing article body")
    entry = Metadata.model_validate_json(metadata)
    facts = []
    for key, quote in entry.facts.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", key):
            raise ValueError(f"{path.name}: invalid fact ID {key}")
        if not quote.strip() or len(quote) > 600 or body.count(quote) != 1:
            raise ValueError(f"{path.name}: quote must appear exactly once: {key}")
        start = body.index(quote)
        facts.append(
            Evidence(fact_id=key, quote=quote, char_start=start, char_end=start + len(quote))
        )
    return Article(entry, body, hashlib.sha256(raw.encode()).hexdigest(), tuple(facts))


def load_corpus(directory: Path = DATA / "kb") -> list[Article]:
    articles = [read_article(path) for path in sorted(directory.glob("*.md"))]
    if not articles:
        raise ValueError("the knowledge base is empty")
    seen = set()
    current: dict[str, int] = {}
    active_facts: set[str] = set()
    for article in articles:
        meta = article.metadata
        key = (meta.id, meta.version)
        if key in seen:
            raise ValueError(f"duplicate document version: {key}")
        seen.add(key)
        if meta.status == "active":
            if meta.id in current or active_facts.intersection(meta.facts):
                raise ValueError(f"conflicting active document or fact: {meta.id}")
            current[meta.id] = meta.version
            active_facts.update(meta.facts)
    for doc, version in seen:
        if doc in current and version > current[doc]:
            raise ValueError(f"superseded version exceeds the active version: {doc}")
    return articles


def corpus_hash(articles: list[Article]) -> str:
    joined = "\n".join(sorted(article.digest for article in articles))
    return hashlib.sha256(joined.encode()).hexdigest()


def ranges(body: str, strategy: Strategy) -> list[tuple[int, int, tuple[str, ...]]]:
    sections: list[tuple[int, int, tuple[str, ...]]] = [(0, len(body), ())]
    if strategy == "heading":
        sections = []
        stack: list[tuple[int, str]] = []
        offset = 0
        for heading in HEADING.finditer(body):
            if body[offset : heading.start()].strip():
                sections.append((offset, heading.start(), tuple(name for _, name in stack)))
            level = len(heading[1])
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading[2].strip()))
            offset = heading.start()
        if body[offset:].strip():
            sections.append((offset, len(body), tuple(name for _, name in stack)))
    output: list[tuple[int, int, tuple[str, ...]]] = []
    for start, end, path in sections:
        terms = list(re.finditer(r"\S+", body[start:end]))
        for index in range(0, len(terms), 56):
            final = min(index + 72, len(terms))
            output.append((start + terms[index].start(), start + terms[final - 1].end(), path))
            if final == len(terms):
                break
    return output


def chunk_articles(articles: list[Article], strategy: Strategy) -> list[Chunk]:
    chunks = []
    for article in articles:
        meta = article.metadata
        for start, end, path in ranges(article.body, strategy):
            text = article.body[start:end]
            key = f"{article.digest}:{strategy}:{start}:{end}"
            chunks.append(
                Chunk(
                    chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
                    doc_id=meta.id,
                    version=meta.version,
                    title=meta.title,
                    category=meta.category,
                    audience=meta.audience,
                    status=meta.status,
                    adversarial=meta.adversarial,
                    heading_path=path,
                    char_start=start,
                    char_end=end,
                    text=text,
                    text_normalized=normalize(text),
                    facts=tuple(
                        f for f in article.facts if start <= f.char_start < f.char_end <= end
                    ),
                )
            )
    return chunks


def feature(token: str) -> int:
    return int.from_bytes(hashlib.blake2s(token.encode(), digest_size=4).digest(), "big")


def sparse_vector(
    text: str, mean_length: float | None = None
) -> dict[str, list[int] | list[float]]:
    counts = Counter(lexical_tokens(text))
    length = counts.total()
    weight = 1.2 * (0.25 + 0.75 * length / mean_length) if mean_length else 0
    values = sorted(
        (feature(token), 2.2 * tf / (tf + weight) if mean_length else 1.0)
        for token, tf in counts.items()
    )
    return {"indices": [index for index, _ in values], "values": [value for _, value in values]}


def validate_feature_hashes(chunks: list[Chunk]) -> None:
    keys: dict[int, str] = {}
    for term in {term for chunk in chunks for term in lexical_tokens(chunk.passage)}:
        index = feature(term)
        if keys.setdefault(index, term) != term:
            raise ValueError(f"BM25 feature collision for {term}")


def stable_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
