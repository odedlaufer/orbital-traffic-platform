SHELL := /bin/bash
.DEFAULT_GOAL := help

.PHONY: help setup lint format

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

setup: ## Install the locked toolchain and git hooks
	uv sync --frozen
	uv run --frozen pre-commit install

lint: ## Lint and check formatting
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .

format: ## Fix lint issues and format
	uv run --frozen ruff check --fix .
	uv run --frozen ruff format .
