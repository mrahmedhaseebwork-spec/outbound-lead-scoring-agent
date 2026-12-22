# Requires Python 3.11+. Override the interpreter with: make demo PYTHON=python3.12
PYTHON ?= python3
VENV   := .venv
BIN    := $(VENV)/bin
DEMO   := .demo
AS_OF  := 2026-12-15

.DEFAULT_GOAL := help
.PHONY: help install install-dev install-agent demo demo-resume demo-reject sample test lint format clean

help:  ## Show targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-14s %s\n", $$1, $$2}'

# Runtime deps only (4 small packages): enough for every demo target.
$(VENV)/.runtime: pyproject.toml
	@$(PYTHON) -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ required; try: make demo PYTHON=python3.11")'
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e .
	@touch $@

# Test and lint tooling on top.
$(VENV)/.dev: $(VENV)/.runtime
	$(BIN)/pip install -q -e ".[dev]"
	@touch $@

install: $(VENV)/.runtime  ## Create .venv with runtime deps (mock mode needs nothing else)

install-dev: $(VENV)/.dev  ## Add pytest, ruff, mypy

install-agent: install  ## Add the Claude Agent SDK (large: bundles the Claude Code CLI)
	$(BIN)/pip install -q -e ".[agent]"

demo: install  ## Full mock run: no keys, no paid services, prints the priority table
	@rm -rf $(DEMO)
	@$(BIN)/lead-scoring score --mode mock --agent deterministic --as-of $(AS_OF) \
		--state $(DEMO)/state.db --out $(DEMO)/out --log-level ERROR --log-file $(DEMO)/run.jsonl --fresh
	@echo "Structured logs: $(DEMO)/run.jsonl"

demo-resume: install  ## Crash after 10 companies, then resume from the checkpoint
	@rm -rf $(DEMO)
	@-$(BIN)/lead-scoring score --mode mock --agent deterministic --as-of $(AS_OF) \
		--state $(DEMO)/state.db --out $(DEMO)/out --log-level ERROR --crash-after 10
	@echo "--- resuming ---"
	@$(BIN)/lead-scoring score --mode mock --agent deterministic --as-of $(AS_OF) \
		--state $(DEMO)/state.db --out $(DEMO)/out --log-level ERROR

demo-reject: install  ## Same run, but the approver rejects spend: paid signals are skipped
	@rm -rf $(DEMO)
	@$(BIN)/lead-scoring score --mode mock --agent deterministic --as-of $(AS_OF) \
		--state $(DEMO)/state.db --out $(DEMO)/out --log-level ERROR --mock-decision rejected --fresh

sample: demo  ## Refresh the committed data/sample_output.{csv,md}
	cp $(DEMO)/out/priority_list.csv data/sample_output.csv
	cp $(DEMO)/out/priority_list.md data/sample_output.md

test: install-dev  ## Run the test suite (offline)
	$(BIN)/pytest -q

lint: install-dev  ## Ruff lint + format check, mypy strict
	$(BIN)/ruff check src tests
	$(BIN)/ruff format --check src tests
	$(BIN)/mypy src

format: install-dev  ## Auto-format
	$(BIN)/ruff check --fix src tests
	$(BIN)/ruff format src tests

clean:  ## Remove venv, demo state and caches
	rm -rf $(VENV) $(DEMO) .pytest_cache .mypy_cache .ruff_cache out state
	find . -name __pycache__ -prune -exec rm -rf {} +
