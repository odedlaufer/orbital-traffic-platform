SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose --profile lake --profile stream --profile orchestrate --profile serve
export OTP_HOME := $(CURDIR)

.PHONY: help setup lint format typecheck test test-integration chaos alerts demo check env up up-test down ps logs lake-init ingest validate publish cleanup

help: ## List targets
	@grep -E '^[a-zA-Z_.-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-17s %s\n", $$1, $$2}'

# ---------------------------------------------------------------- dev

setup: ## Install the locked toolchain and git hooks
	uv sync --frozen
	uv run --frozen pre-commit install

lint: ## Lint and check formatting
	uv run --frozen ruff check .
	uv run --frozen ruff format --check .

format: ## Fix lint issues and format
	uv run --frozen ruff check --fix .
	uv run --frozen ruff format .

typecheck: ## Static type check (mypy --strict)
	uv run --frozen mypy

test: ## Unit tests (no services needed)
	uv run --frozen pytest -m "not integration"

test-integration: .env ## Integration tests against the running stack
	uv run --frozen pytest -m integration

chaos: .env ## Fault tests CH-1 to CH-5, unit and integration (make up first; docs/fault-tests.md)
	uv run --frozen pytest -m chaos

alerts: ## Open alerts and the changes of the last 24 hours (Kestra checks every 5 minutes)
	@uv run --frozen python -m alerts.check --show

demo: .env ## The SLOs of the PRD, measured on the running platform (make up first)
	@uv run --frozen python -m demo.slos

check: lint typecheck test ## Lint, type check and test

# ---------------------------------------------------------------- platform

env: .env ## Generate .env with random local secrets (kept if it exists)

.env:
	@umask 077; { \
	    echo "POSTGRES_PASSWORD=$$(openssl rand -hex 24)"; \
	    echo "LAKEFS_ENCRYPT_SECRET_KEY=$$(openssl rand -hex 32)"; \
	    echo "S3_ACCESS_KEY_ID=AKIA$$(openssl rand -hex 8 | tr a-f A-F)"; \
	    echo "S3_SECRET_ACCESS_KEY=$$(openssl rand -hex 20)"; \
	    echo "LAKEFS_ACCESS_KEY_ID=AKIA$$(openssl rand -hex 8 | tr a-f A-F)"; \
	    echo "LAKEFS_SECRET_ACCESS_KEY=$$(openssl rand -hex 20)"; \
	    echo "KESTRA_DB_PASSWORD=$$(openssl rand -hex 24)"; \
	    echo "KESTRA_ADMIN_USER=admin@example.com"; \
	    echo "KESTRA_ADMIN_PASSWORD=Otp9$$(openssl rand -hex 12)"; \
	} > $@
	@echo "wrote $@"

up: .env image ## Start the platform and wait until healthy
	$(COMPOSE) up -d --wait --wait-timeout 180

up-test: .env image ## Start only what the integration tests use: lake and stream, no Kestra (CI)
	docker compose --profile lake --profile stream up -d --wait --wait-timeout 180

# Everything of ours joins this network, including the task containers Kestra starts (flows/*.yml).
NETWORK := orbital-traffic-platform_default

.PHONY: solo

solo: ## Stop every other project's containers, then start only this platform (for demos)
	@running="$$(docker ps --format '{{.ID}} {{.Names}}')" || exit 1; \
	ours=" $$(docker ps -q --filter network=$(NETWORK) | tr '\n' ' ') "; \
	others=""; \
	while read -r id name; do \
	    case "$$ours" in *" $$id "*) ;; *) others="$$others $$name" ;; esac; \
	done <<< "$$running"; \
	if [ -n "$$running" ] && [ -n "$$others" ]; then \
	    echo "stopping other containers; start them again with:"; \
	    echo "  docker start$$others"; \
	    docker stop $$others > /dev/null; \
	else \
	    echo "no other containers running"; \
	fi
	@$(MAKE) --no-print-directory up
	@$(MAKE) --no-print-directory ps

down: ## Stop the platform (data volumes are kept)
	$(COMPOSE) down

ps: ## Show service state and health
	$(COMPOSE) ps -a --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'

logs: ## Follow platform logs
	$(COMPOSE) logs -f --tail=100

lake-init: .env ## Create the lakeFS repository if missing (stack must be up)
	uv run --frozen python -m ingest.lake init

SOURCE ?= spacetrack

ingest: .env ## Ingest onto a new branch: make ingest [SOURCE=spacetrack] | SOURCE=celestrak GROUPS="..."
	uv run --frozen python -m ingest.run $(SOURCE) $(GROUPS)

validate: .env ## Run DQ checks on an ingest branch: make validate [BRANCH=ingest-celestrak-...]
	uv run --frozen python -m validate.checks $(if $(BRANCH),--branch $(BRANCH),--latest)

publish: .env ## Audit an ingest branch and merge it to main if it passes: make publish [BRANCH=...]
	uv run --frozen python -m validate.publish $(if $(BRANCH),--branch $(BRANCH),--latest)

.PHONY: pipeline

pipeline: .env ## Ingest, then audit and publish that branch: make pipeline [SOURCE=spacetrack|satcat|history]
	uv run --frozen python -m validate.pipeline $(SOURCE) $(GROUPS)

.PHONY: storm-impact

storm-impact: .env ## How much faster objects sink during storms, from history and Kp (FR-AN4)
	uv run --frozen python -m analytics.decay

.PHONY: manoeuvres

manoeuvres: .env ## Find manoeuvres in the orbit history, debris as a test for false alarms (FR-AN2)
	uv run --frozen python -m analytics.manoeuvres

.PHONY: population

population: .env ## Population tables for the newest catalog snapshot (FR-AN1)
	uv run --frozen python -m analytics.population

.PHONY: screen

screen: .env ## Screen the newest catalog 72 h ahead and publish: [WORKERS=all] [HOURS=n prints only]
	uv run --frozen python -m screening.run $(if $(HOURS),--hours $(HOURS),) $(if $(WORKERS),--workers $(WORKERS),)

.PHONY: space-weather space-weather-history

space-weather: ## Current solar wind, Kp and alerts, and how complete the last 24 hours are
	uv run --frozen python -m spaceweather.status

space-weather-history: ## Load Kp and hourly solar wind since 2016, only what changed
	uv run --frozen python -m spaceweather.history

.PHONY: validate-socrates

validate-socrates: .env ## Compare the screening with the newest CelesTrak SOCRATES report
	uv run --frozen python -m validation.socrates --workers 4

.PHONY: benchmark

benchmark: .env ## Time the screening on the newest catalog, about 15 min: [ONLY=BM-1]
	uv run --frozen python -m screening.benchmark $(if $(ONLY),--only $(ONLY),)

.PHONY: benchmark-step-size

benchmark-step-size: .env ## Compare steps of 30, 60 and 120 s with the saved SOCRATES report (BM-4)
	uv run --frozen python -m validation.step_size

.PHONY: api-openapi api-latency globe-fixture globe

api-openapi: ## Write api/openapi.json again after a deliberate change of the API
	uv run --frozen python -m api.openapi

api-latency: ## Measure the latency of the running API (target: p95 below 300 ms)
	uv run --frozen python -m api.latency

globe-fixture: ## Write the positions the Rust propagator must reproduce, after a deliberate change
	uv run --frozen python -m globe.fixture

globe: ## Open the 3D globe in the browser (served by the API: make up first)
	@open http://127.0.0.1:8081/globe 2>/dev/null || xdg-open http://127.0.0.1:8081/globe

.PHONY: report-data report report-preview report-publish doc-images

QUARTO := uv run --frozen --group reports quarto

report-data: .env ## Export the newest gold tables to reports/data (then commit them)
	uv run --frozen python -m analytics.export

report: ## Build the static reports into reports/_site
	$(QUARTO) render reports

report-preview: ## Open the reports in the browser and rebuild them on change
	$(QUARTO) preview reports

doc-images: ## Draw the charts of the documents in docs/images from reports/data
	uv run --frozen --group reports python reports/images.py

report-publish: ## Publish the committed reports to the public gh-pages branch
	@git diff --quiet HEAD -- reports || { echo "commit the changes in reports/ first"; exit 1; }
	@$(MAKE) --no-print-directory report
	@touch reports/_site/.nojekyll
	@repo="$$PWD"; export GIT_INDEX_FILE="$$(mktemp -d)/index"; cd reports/_site && \
	    git --git-dir="$$repo/.git" --work-tree=. add -A -f . && \
	    tree="$$(git --git-dir="$$repo/.git" write-tree)" && cd "$$repo" && \
	    commit="$$(git commit-tree "$$tree" -m "reports from $$(git rev-parse --short HEAD)")" && \
	    git push -q -f origin "$$commit:refs/heads/gh-pages" && echo "published to gh-pages"

.PHONY: history-sample history-plan history-download

history-sample: .env ## Pick the GP history sample from SATCAT on main (once, then commit it)
	uv run --frozen python -m ingest.history sample

history-plan: ## Show the GP history downloaded so far and what is left (sends nothing)
	uv run --frozen python -m ingest.history plan

history-download: .env ## Download the remaining GP history, one query a minute: [N=1] to limit it
	uv run --frozen python -m ingest.history download $(if $(N),--max-queries $(N),)

cleanup: .env ## Delete merged and expired ingest branches (DRY_RUN=1 to preview)
	uv run --frozen python -m validate.cleanup $(if $(DRY_RUN),--dry-run,)

PIPELINE := $(COMPOSE) --profile jobs

.PHONY: image job

image: .env ## Build the pipeline image (otp-pipeline:dev)
	$(PIPELINE) build pipeline

job: .env ## Run one module in the pipeline image: make job ARGS="ingest.run satcat"
	$(PIPELINE) run --rm pipeline $(ARGS)
