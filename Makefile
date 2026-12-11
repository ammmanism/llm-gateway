# Cross-platform targets (Windows + POSIX). Recipes invoke Python modules
# rather than shell utilities so they behave identically everywhere.
PYTHON ?= python

.PHONY: help setup lint format typecheck test chaos up down loadtest bench-plot clean

help: ## Show available targets
	$(PYTHON) -c "import pathlib; [print(l.rstrip()) for l in pathlib.Path('Makefile').read_text().splitlines() if l.startswith('.PHONY') or '##' in l]"

setup: ## Install the package with dev extras (incl. ruff, mypy, pytest, fakeredis)
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -e ".[dev]"

lint: ## ruff check + format check (the CI gate)
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .

format: ## Auto-format + auto-fix lint issues
	$(PYTHON) -m ruff format .
	$(PYTHON) -m ruff check . --fix

typecheck: ## mypy over src/
	$(PYTHON) -m mypy src/

test: ## Run the full pytest suite
	$(PYTHON) -m pytest tests/ -q

chaos: ## Run failover/chaos evidence script
	$(PYTHON) benchmarks/failover_recovery.py

up: ## Start local services via docker compose (requires docker-compose.yml)
	docker compose up -d

down: ## Stop local services
	docker compose down

loadtest: ## Headless locust load test against a running gateway (load_tests/locustfile.py)
	$(PYTHON) -m locust -f load_tests/locustfile.py --headless -u 10 -r 1 -t 30s --host http://localhost:8000

bench-plot: ## Regenerate benchmark evidence plots/reports
	$(PYTHON) benchmarks/plot_evidence.py

clean: ## Remove caches (cross-platform)
	$(PYTHON) -c "import shutil,pathlib; [shutil.rmtree(p, ignore_errors=True) for p in [pathlib.Path('.pytest_cache'), pathlib.Path('src/llm_gateway.egg-info')]]; [shutil.rmtree(p, ignore_errors=True) for p in pathlib.Path('.').rglob('__pycache__')]"
