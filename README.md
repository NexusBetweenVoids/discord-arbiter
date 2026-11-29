# Arbiter

Self-hosted Discord bot that settles arguments. Short verdicts, always a winner.

Arbiter quietly records messages in channels it is told to watch. When summoned
(`@Arbiter …` or `/ask`) it picks the relevant part of the conversation and replies
with a short, decisive answer, typically naming the winner of a dispute.

> Status: early scaffolding. Bot logic is not implemented yet.
> Full design: [docs/SPEC.md](docs/SPEC.md).

## Setup

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
cp .env.example .env      # fill in DISCORD_TOKEN, LLM_API_KEY, LLM_MODEL, ...
uv sync
uv run python -m arbiter
uv run ruff check . && uv run pytest
uvx pre-commit install  # optional: gitleaks + ruff hooks
```

Configuration keys are documented in `.env.example` and docs/SPEC.md §5.
Discord application setup: docs/SPEC.md §13.

## Deployment

Images are published to `ghcr.io/nexusbetweenvoids/discord-arbiter`
(tags: `main`, `sha-<commit>`, and `vX.Y.Z` / `X.Y` on releases).
Use [deploy/compose.yaml](deploy/compose.yaml) (works in Dockhand): put `.env` next to it,
set `ARBITER_TAG` to a pinned tag, and `docker compose up -d`. Data lives in the `arbiter-data` volume at `/data`.

## License

[AGPL-3.0-only](LICENSE).
