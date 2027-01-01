#!/usr/bin/env bash
# Tear down the uvicorn session recorded by start.sh (idempotent).
set -euo pipefail
: "${CHECKOUT_ARTIFACTS:?}"

PIDS="${CHECKOUT_ARTIFACTS}/pids.txt"
[[ -f "$PIDS" ]] || exit 0

while read -r pid; do
  [[ -n "$pid" ]] || continue
  if kill -0 "$pid" 2>/dev/null; then
    # setsid made this pid the session leader; kill the whole process group.
    kill -- -"$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true
    pkill -P "$pid" 2>/dev/null || true
  fi
done <"$PIDS"

rm -f "$PIDS"