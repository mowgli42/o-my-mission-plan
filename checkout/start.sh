#!/usr/bin/env bash
# Start FastAPI (UI + API) on the checkout-assigned loopback port.
set -euo pipefail
: "${CHECKOUT_ARTIFACTS:?}"
: "${PORT:?}"
: "${LOOP_ROOT:?}"

# shellcheck source=/dev/null
source "${LOOP_ROOT}/scripts/checkout/_lib.sh"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PIDS="${CHECKOUT_ARTIFACTS}/pids.txt"
: >"$PIDS"

if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
  .venv/bin/pip install -e '.[test]' -q
elif ! .venv/bin/python -c "import omy_mission_plan" 2>/dev/null; then
  .venv/bin/pip install -e '.[test]' -q
fi

setsid .venv/bin/python -m uvicorn omy_mission_plan.app:app --host 127.0.0.1 --port "$PORT" \
  >>"${CHECKOUT_ARTIFACTS}/uvicorn.log" 2>&1 &
echo $! >>"$PIDS"
wait_for_port "$PORT" 45