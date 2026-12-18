# Persian retrieval and grounded answers

```mermaid
flowchart LR
  M[Versioned Markdown] --> I[Ingest and publish collection alias]
  I --> Q[(Qdrant dense and sparse vectors)]
  U[FastAPI chat] --> E[Normalize and embed question]
  E --> Q
  Q --> R[Dense and BM25 prefetch, RRF]
  R --> C[Multilingual cross-encoder]
  C --> G[Evidence threshold]
  G --> S[Optional Qwen selector via Go gateway]
  G --> A[Source-text answer or abstention]
  S --> A
```

## Run on a CPU

Docker Desktop and a Python environment with `requirements-dev.txt` are sufficient for the container profile. Model weights stay in the ignored `.models` directory. Downloads verify the model revision and SHA-256. The locked and measured CPU profile uses E5 for embeddings and token-level reranking, plus extractive answers. It runs with the E5 artifacts alone.

```powershell
python -m scripts.fetch_models e5
docker compose -f compose.yaml -f compose.rag.yaml up --build --wait qdrant models
python -m scripts.rag ingest
docker compose -f compose.yaml -f compose.rag.yaml up --build --wait
```

Use the [README chat request](../README.md) with a Persian policy question. The RAG stream adds a `retrieving` stage, document IDs, versions, original character spans, inference timings and the generation mode. It preserves the phase 1 endpoint and authentication. The deployed demo audience defaults to passenger. Driver visibility is exercised by the evaluation and integration tests.

The recorded run used Qdrant in Docker and both Python services on Windows. To reproduce that layout, start Qdrant with `docker compose -f compose.yaml -f compose.rag.yaml up --wait qdrant`. With the pinned packages from `requirements-models.txt`, start `python -m uvicorn support_api.rag.inference:app --host 127.0.0.1 --port 8010` in a separate terminal. Ingest and start the chat API as follows.

```powershell
python -m scripts.rag ingest
$env:RAG_ENABLED = '1'
$env:CHAT_KEY = 'rahro-local-chat'
$env:GATEWAY_KEY = 'rahro-local-gateway'
python -m uvicorn support_api.main:app --host 127.0.0.1 --port 8000
```

To select evidence with Qwen through the gateway, verify the local weights and add the third Compose file. The gateway exposes loopback port 8080 for the evaluation script.

```powershell
python -m scripts.fetch_models qwen
docker compose -f compose.yaml -f compose.rag.yaml -f compose.llm.yaml up --build --wait
```

For selector transport verification without LLM weights, use `docker compose -f compose.yaml -f deploy/compose.selector-smoke.yaml up --build --wait gateway`. Run the native API with `RAG_GENERATION=selector` and use `python -m scripts.rag_http_smoke`. The two deterministic gateway providers understand the selector schema. Setting `MOCK_A_MODE=fail` exercises the fallback.

Qdrant and model endpoints bind to loopback for ingestion and evaluation. Use one index publisher at a time. Ingestion compares the content and model fingerprint against the live alias, writes a new collection, checks the exact point count and switches the alias atomically. Old snapshots are retained for rollback. The first ingest must run before the API can pass its readiness check. `/metrics` exposes outcome counters and stage latency histograms without logging prompts. Use `docker compose ... down` with the same set of Compose files to stop the stack. The named Qdrant volume preserves the index.

## Reproduce the evaluation

```powershell
python -m scripts.rag dev --reranker e5_interaction --without-second-encoder --output results/local/phase2/dev
python -m scripts.rag test --lock results/local/phase2/dev/selection.json --output results/local/phase2/test
python -m scripts.rag answers --lock results/local/phase2/dev/selection.json --output results/local/phase2/answers --generation extractive
$env:RAG_LIVE = '1'
python -m pytest -q tests/test_rag_live.py
```

Use `--generation selector` to evaluate with the local LLM profile. To test the candidate BGE and MiniLM configurations, fetch both pinned artifacts and run `python -m scripts.rag dev --reranker bge --output results/local/phase2/bge-dev`. Preserve the existing holdout record when exploring a new configuration. The answer grader compares selected fact IDs and original source spans to the dataset. Its CSV carries blank columns for independent human judgments. Model-provided usage is recorded when available. External API prices and local compute costs are left unknown.

Run `python -m scripts.rag encoder-dev --output results/local/phase2/encoders` to compare E5 and MiniLM on the same heading-aware chunks. The recorded comparison used identical tokenization. The optional `scripts.check_shared_tokenizer` command reproduces that setup from the original E5 or MiniLM SentencePiece file and the two verified weight files. It checks token IDs on dev inputs before preparing a local model directory.

## Retrieval decisions

- **Normalize for matching.** The same Unicode, Persian/Arabic letter, numeral and half-space rules run at index and query time. Citations retain the exact original wording. Fixed and heading-aware strategies use the same overlapped word budget and track model truncation separately.
- **Use the Query API for sparse and dense search.** The sparse document vector stores the BM25 term-frequency factor. The query vector applies unit weights and Qdrant adds IDF. Both prefetch branches and the fused query require current documents for the configured audience. All reported retrieval experiments use exact dense search over the small snapshot. This does not measure large-index recall or HNSW throughput. [Qdrant hybrid Query API](https://qdrant.tech/documentation/search/hybrid-queries/)
- **Rerank candidates in a separate CPU service.** The measured profile uses E5 token vectors to score each query token against its closest passage token, then averages those similarities. The rank blend combines this list with the initial Qdrant list. The E5 and MiniLM encoders use mean pooling for dense retrieval. The optional BGE cross-encoder produces one score per query–passage pair. All artifacts are pinned in [the model lock](../data/model-lock.json). [E5 model card](https://huggingface.co/intfloat/multilingual-e5-small) · [MiniLM model card](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2) · [BGE reranker](https://huggingface.co/BAAI/bge-reranker-v2-m3) · [Qwen GGUF](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF)
- **Ground answers in original spans.** The answer renderer takes quotes from validated indexed spans. When enabled, the LLM can only choose numbered evidence items. Unknown IDs, malformed selections and weak evidence produce abstentions. A quote can be valid text and still be irrelevant to the question, so the evaluation reports both quote support and agreement with gold facts.
- **Separate calibration from the held-out report.** Dev determines the chunker, rank blend and evidence threshold. The held-out comparison uses the preselected config, with paired bootstrap resampling grouped by related fact families. The CI gate uses pinned dev vectors with real Qdrant and can be exercised with `python -m scripts.rag_gate --degrade`. See [the recorded evaluation](../results/phase2/README.md).
