#!/usr/bin/env bash
# Fast liveness: health, UI shell, plan cycle, pytest suite.
set -euo pipefail
: "${PORT:?}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

BASE="http://127.0.0.1:${PORT}"

health="$(curl -fsS "${BASE}/api/health")"
grep -q '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$health"

ui="$(curl -fsS "${BASE}/")"
grep -q 'o-my Mission Plan' <<<"$ui"
grep -q 'PSAB' <<<"$ui"

plan="$(curl -fsS -X POST "${BASE}/api/plan")"
grep -q '"go"' <<<"$plan"
grep -q '"launch_base_id"[[:space:]]*:[[:space:]]*"OEPS"' <<<"$plan"

[[ -x .venv/bin/python ]] || { echo "smoke: missing .venv (run start.sh first)" >&2; exit 1; }
.venv/bin/python -m pytest -q