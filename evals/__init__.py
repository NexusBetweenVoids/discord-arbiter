"""Offline prompt evals for Arbiter (not part of CI; ``pytest`` only collects ``tests/``).

The harness drives the real :class:`arbiter.pipeline.Pipeline` (real prompts, real payload
rendering, real output filter) on a temporary SQLite database seeded from the repo's chat
fixtures, then scores what came out.

    uv run python -m evals.run           # fake model: plumbing/format + input-token inventory
    uv run python -m evals.run --live    # real model: LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
    uv run python -m evals.run --live -k planted --repeat 3 --json out.json
    uv run --with tiktoken python -m evals.run --inventory   # o200k token counts

``--live`` reads the three ``LLM_*`` variables from the environment (``LLM_REASONING`` too,
default off) and never prints the key. Without tiktoken, token counts use the ~4 chars/token
estimate; either way they are estimates for DeepSeek's own tokenizer.
"""
