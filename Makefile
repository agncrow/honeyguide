.PHONY: install lint format typecheck test test-fast crash-test eval-gate docs docs-serve db-up db-down check clean

PG_DSN ?= postgresql://honeyguide:honeyguide@localhost:5432/honeyguide

install:
	uv sync --all-groups

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff check --fix .
	uv run ruff format .

typecheck:
	uv run mypy

test:
	uv run pytest

test-fast:
	uv run pytest -m "not crash and not slow"

test-pg:
	HONEYGUIDE_TEST_PG_DSN=$(PG_DSN) uv run pytest

crash-test:
	uv run pytest -m crash

eval-gate:
	cd examples/lead-assignment && uv run honeyguide eval run evals/lead-assignment.yaml --baseline evals/baseline.json --gate
	cd examples/lead-assignment && uv run honeyguide eval run evals/recorded-runs.yaml --gate
	cd examples/lead-assignment && uv run honeyguide eval run evals/attacks.yaml --runs 3 --gate

docs:
	uv run --group docs mkdocs build --strict

docs-serve:
	uv run --group docs mkdocs serve

db-up:
	docker compose up -d postgres

db-down:
	docker compose down

check: lint typecheck test

clean:
	rm -rf .mypy_cache .ruff_cache .pytest_cache .hypothesis site dist build
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
