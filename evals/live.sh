#!/bin/sh
# Runs inside evals/live.Dockerfile: preflight, new code on both models, old code on the old
# model, then the comparison. Reads ANTHROPIC_API_KEY from the environment and never prints it
# (no `set -x`). Results: /out/*.json and stdout. Arguments go to every run, e.g. -k look_back.
set -eu
if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  echo "ANTHROPIC_API_KEY is not set in the container's environment" >&2
  exit 2
fi
OLD_MODEL=claude-opus-5-5
NEW_MODEL=claude-opus-5-6
export LLM_EFFORT="${LLM_EFFORT:-low}"
unset LLM_MODEL SELECTOR_MODEL SELECTOR_EFFORT 2>/dev/null || true

run() { # run <tree> <arguments...>
  tree=$1
  shift
  (cd "/$tree" && ".venv/bin/python" -m evals.run --provider anthropic "$@")
}

run new --preflight --model "$NEW_MODEL" --model "$OLD_MODEL"
run new --live --repeat "${REPEAT:-3}" --model "$OLD_MODEL" --model "$NEW_MODEL" \
  --json /out/new.json "$@"
run old --live --repeat "${REPEAT:-3}" --model "$OLD_MODEL" --json /out/old.json "$@"
run new --compare /out/old.json "/out/new.$OLD_MODEL.json" "/out/new.$NEW_MODEL.json" |
  tee /out/comparison.txt
