# syntax=docker/dockerfile:1

# Base images are pinned by digest (multi-arch index); Dependabot (docker) bumps them.
# ---- build stage: resolve locked deps into a venv with uv ----
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# ---- runtime stage ----
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime

ARG ARBITER_VERSION=dev
ARG GIT_COMMIT=unknown

LABEL org.opencontainers.image.title="Arbiter" \
      org.opencontainers.image.description="Self-hosted Discord bot that settles arguments." \
      org.opencontainers.image.source="https://github.com/NexusBetweenVoids/discord-arbiter" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${ARBITER_VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT}"

ENV ARBITER_VERSION=${ARBITER_VERSION} \
    GIT_COMMIT=${GIT_COMMIT} \
    PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/data/arbiter.sqlite3

RUN groupadd --system --gid 10001 arbiter \
 && useradd --system --uid 10001 --gid arbiter --home-dir /app --shell /usr/sbin/nologin arbiter \
 && mkdir -p /data && chown arbiter:arbiter /data

WORKDIR /app
COPY --from=builder --chown=arbiter:arbiter /app/.venv /app/.venv

USER arbiter
VOLUME ["/data"]

# Healthy while the bot keeps touching /data/heartbeat (written every 30 s when connected).
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "arbiter.healthcheck"]

CMD ["python", "-m", "arbiter"]
