"""Prompt evals for Arbiter.

The harness drives the real :class:`arbiter.pipeline.Pipeline` (real prompts, personality,
payload rendering, output filter) through the bot's real provider client on a temporary SQLite
database seeded from the repo's chat fixtures, then scores what came out.

    uv run python -m evals.run                         # offline: scripted model, openrouter client
    uv run python -m evals.run --provider anthropic    # offline: scripted model, Anthropic client
    uv run python -m evals.run --personality based     # neutral (default) / spicy / roast / based
    uv run python -m evals.run --provider anthropic --live --json out.json   # real model
    uv run --with tiktoken python -m evals.run --inventory   # o200k token counts

Offline runs need no network or key (:mod:`evals.offline` stands in for the SDKs) and run in CI
via ``tests/test_evals.py``. ``--live`` is opt-in and reads its key from the environment only
(``ANTHROPIC_API_KEY`` or ``LLM_API_KEY``), never printing it. Without tiktoken, token counts use
the ~4 chars/token estimate; either way they are estimates for the provider's own tokenizer.
"""
