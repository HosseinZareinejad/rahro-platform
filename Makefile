.PHONY: up down smoke verify test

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
