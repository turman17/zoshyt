#!/usr/bin/env bash
# Fast checks: lint, format, tests. Agents run this before saying done, and the
# agent-kit Stop hook runs it automatically. Keep it under ~60s.
set -uo pipefail
cd "$(dirname "$0")/.."
export CI=1
fail=0
run() { echo "→ $*"; "$@" || fail=1; }

run uv run ruff check .
run uv run ruff format --check .
run uv run pytest -q -x
exit $fail
