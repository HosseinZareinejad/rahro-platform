.PHONY: up down smoke verify test rag-deps rag-up ingest eval-retrieval eval-answers agent-up agent-down verify-agent eval-agent agent-gate k8s-drill hpa-drill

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

AGENT_COMPOSE = docker compose -p rahro-agent -f compose.yaml -f compose.agent.yaml

agent-up:
	$(AGENT_COMPOSE) up --build --wait

agent-down:
	$(AGENT_COMPOSE) down -v

verify-agent:
	python -m scripts.verify_phase3 --output results/local/phase3

eval-agent:
	python -m scripts.eval_agent --output results/local/phase5/agent

agent-gate: eval-agent
	python -m scripts.agent_gate results/local/phase5/agent/metrics.json

k8s-drill:
	python -m scripts.k8s_drill --output results/local/phase6

hpa-drill:
	python -m scripts.hpa_drill --output results/local/phase6/hpa
