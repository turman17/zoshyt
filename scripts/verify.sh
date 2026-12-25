#!/usr/bin/env bash
# Fast checks: lint, format, tests. Agents run this before saying done, and the
# agent-kit Stop hook runs it automatically. Keep it under ~60s.
# The parts run side by side; only failed ones print their output.
set -uo pipefail
cd "$(dirname "$0")/.."
export CI=1

# Once, first: parallel `uv run` calls would each try to update the environment.
uv sync --quiet || exit 1

logs=$(mktemp -d) || exit 1
trap 'rm -rf "$logs"' EXIT
names=() pids=()

# Background jobs of a script ignore Ctrl+C (SIGINT), and so would the programs under test.
normal_sigint='import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
os.execvp(sys.argv[1], sys.argv[1:])'

part() {
  local name=$1
  shift
  echo "→ $name: $*"
  uv run --no-sync python -c "$normal_sigint" "$@" >"$logs/$name" 2>&1 &
  names+=("$name") pids+=($!)
}
tests() {
  local name=$1
  shift
  part "$name" python -m pytest -q -x -p no:cacheprovider "$@"
}

part lint ruff check .
part format ruff format --check .
# Groups that take about the same time. The two halves of e2e are each other's opposite.
tests kernel tests/test_kernel.py
tests commands tests/test_{commands,results,texts}.py
tests e2e-quit tests/test_e2e.py -k "quitting or no_ai"
tests e2e tests/test_e2e.py -k "not (quitting or no_ai)"
tests notebook tests/test_app.py
tests feed tests/test_{feed,files,pictures,runs,watch}.py
# Everything else, so that a new test file is never left out.
tests rest --ignore=tests/test_{kernel,commands,results,texts,e2e,app,feed,files,pictures,runs,watch}.py

fail=0
for i in "${!pids[@]}"; do
  if wait "${pids[$i]}"; then
    echo "✓ ${names[$i]}: $(tail -n 1 "$logs/${names[$i]}")"
  else
    fail=1
    echo "✗ ${names[$i]}"
    cat "$logs/${names[$i]}"
  fi
done
exit $fail
