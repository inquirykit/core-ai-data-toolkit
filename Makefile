# Day-to-day commands; `make` alone lists them. Local work needs uv
# (https://docs.astral.sh/uv/) and, for the browser pages, Node 22.12+.
.DEFAULT_GOAL := help
# Podman: make up COMPOSE="podman compose"
COMPOSE ?= docker compose
# What pyright checks: the wiring, and the packages that pass it clean. A package joins once it does.
TYPED := src/api/app.py src/alerts src/buckets src/core src/evidence src/ingest src/monitoring src/views

help:  ## List these commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

install:  ## Python dependencies into .venv (from uv.lock) and the browser pages
	uv sync
	cd frontend && npm ci && npm run build

run:  ## Start the server on :8000 (first start logs the setup wizard's link)
	uv run main.py

dev:  ## Start the server with auto-reload
	RELOAD=true uv run main.py

restore:  ## Restore a backup with the service stopped: make restore FILE=data/backups/backup-....tar.zst [IDENTITY=key.txt]
	uv run main.py restore "$(FILE)" $(if $(IDENTITY),--identity "$(IDENTITY)")

# The test files spread over every core; a file's tests run in one process, in their order, around its client. The
# files that took longest last time go first (tests/conftest.py orders them), not xdist's order by number of tests.
test:  ## Unit tests, Python and frontend (no model downloads, no torch needed)
	uv run pytest -n auto --dist loadfile --no-loadscope-reorder
	cd frontend && npm test

lint:  ## Unused imports and variables, undefined names (ruff); the wiring's types (pyright on TYPED); the frontend's types (tsc)
	uv run ruff check .
	uvx pyright==1.1.414 --pythonpath "$$(uv run python -c 'import sys; print(sys.executable)')" $(TYPED)
	cd frontend && npm run typecheck

lock:  ## After editing pyproject.toml: refresh uv.lock and the requirements files the image installs (CPU, CUDA)
	uv lock
	# env -u: a GPU host's UV_NO_GROUP=cpu would put the CUDA packages in the CPU export
	env -u UV_NO_GROUP uv export --no-dev --no-hashes --no-emit-project --emit-index-url -o requirements.txt
	# No index URLs here: given PyTorch's CPU index, pip would take its torch X+cpu for torch==X.
	uv export --no-dev --no-group cpu --no-hashes --no-emit-project -o requirements.cuda.txt

up:  ## Build the image and start the container (TORCH=cuda make up: with an NVIDIA GPU)
	$(COMPOSE) $(if $(filter cuda,$(TORCH)),-f docker-compose.yml -f docker-compose.cuda.yml) up --build -d

down:  ## Stop the container (volumes with weights and settings are kept)
	$(COMPOSE) down

logs:  ## Follow the container's logs
	$(COMPOSE) logs -f

zip:  ## Zip the project's files (what git tracks, no .env or data/) into dist/
	scripts/make_zip.sh

.PHONY: help install run dev test lint lock up down logs zip restore
