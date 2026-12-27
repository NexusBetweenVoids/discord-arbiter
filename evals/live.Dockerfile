# Throwaway image for a live before/after eval run (docs/RUNBOOK.md "Live eval run"). The build
# context holds two source trees: new/ (this checkout) and old/ (the code to compare with, with
# new/evals copied over its own). Same pinned bases as the bot's Dockerfile. No key at build time.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY new /new
COPY old /old
RUN cd /new && uv sync --locked --no-dev && cd /old && uv sync --locked --no-dev
CMD ["sh", "/new/evals/live.sh"]
