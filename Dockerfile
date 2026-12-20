# syntax=docker/dockerfile:1
# Pipeline image: our modules (ingest, validate, analytics, screening, spaceweather, api) with their
# locked runtime dependencies.
# Kestra runs one module per task, e.g. `ingest.run spacetrack` (ENTRYPOINT is `python -m`).
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv

FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project

COPY ingest ./ingest
COPY validate ./validate
COPY analytics ./analytics
COPY screening ./screening
COPY spaceweather ./spaceweather
COPY api ./api
COPY globe ./globe
COPY alerts ./alerts
# The globe's propagator: the release pinned in globe/release.json, checked by SHA-256 (ADR-0016).
RUN python -m globe.fetch /app/globe/web/pkg

# Source state (rate limits, blocks) lives in /app/data, bind-mounted from the host's data/.
# Ray keeps the token of its local cluster in the home folder.
RUN useradd --uid 10001 --create-home pipeline && mkdir -p /app/data && chown pipeline /app/data
USER pipeline

ENTRYPOINT ["python", "-m"]
CMD ["ingest.run", "--help"]
