.PHONY: up down smoke verify test rag-deps rag-up ingest eval-retrieval eval-answers

RAG_COMPOSE = docker compose -f compose.yaml -f compose.rag.yaml
RUN_DIR ?= results/local/phase2

up:
	docker compose up --build --wait

down:
	docker compose down

smoke:
	python scripts/verify_phase1.py --case normal

verify:
	python scripts/verify_phase1.py --output results/local/compose-checks.json

test:
	python -m ruff format --check .
	python -m ruff check .
	python -m mypy
	python -m pytest -q

rag-deps:
	$(RAG_COMPOSE) up --build --wait qdrant models

ingest:
	python -m scripts.rag ingest

rag-up:
	$(RAG_COMPOSE) up --build --wait

eval-retrieval:
	python -m scripts.rag dev --reranker e5_interaction --without-second-encoder --output $(RUN_DIR)/dev
	python -m scripts.rag test --lock $(RUN_DIR)/dev/selection.json --output $(RUN_DIR)/test

eval-answers:
	python -m scripts.rag answers --lock $(RUN_DIR)/dev/selection.json --output $(RUN_DIR)/answers --generation extractive
