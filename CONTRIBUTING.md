# Contributing

Arbiter is a small self-hosted bot for a few private servers; issues and pull requests are
welcome, but features are scoped by [docs/SPEC.md](docs/SPEC.md).

## Setup

```sh
uv sync                       # Python 3.12, locked dependencies
uvx pre-commit install        # gitleaks + ruff on every commit
```

## Before you open a PR

```sh
uv run ruff check src tests
uv run ruff format --check src tests
uv run pyright                # strict for src/, basic for tests/
uv run pytest -n auto         # live integration tests skip themselves
```

CI runs the same checks plus `pip-audit` and a full-history gitleaks scan, and enforces a
coverage floor.

## Conventions

- **One PR per change set**, with a body that says what changed, how it was tested, and any
  questions for the owner (they are collected in
  [docs/OPEN_QUESTIONS.md](docs/OPEN_QUESTIONS.md)).
- **Tests first for bugs:** add a test that fails on `main`, then fix.
- **User-facing text** lives in `src/arbiter/messages.py` (snapshot-tested): one line, what
  happened, then what to do.
- **New setting?** Add it to `src/arbiter/config.py`, `.env.example`,
  `deploy/compose.yaml` and the README configuration table — `tests/test_docs.py` fails
  otherwise. The same goes for slash commands and their options (README commands table).
- **Never** log message content, member names or channel names; never commit secrets
  (`.env` is git-ignored).
- Schema changes are new entries appended to `MIGRATIONS` in `src/arbiter/schema.py`
  (additive only; the bot takes a verified backup before migrating).

## License

By contributing you agree that your contribution is licensed under
[AGPL-3.0-only](LICENSE).
