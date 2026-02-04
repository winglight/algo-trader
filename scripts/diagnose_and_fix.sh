#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
API_SERVICE_URL="${API_SERVICE_URL:-http://localhost:8000}"
PY311_ACTIVATE="${PY311_ACTIVATE:-}"
if [[ -n "${PY311_ACTIVATE}" ]]; then
  # shellcheck disable=SC1090
  source "${PY311_ACTIVATE}"
fi
cd "${ROOT_DIR}"
python3 "tools/strategy_watchdog.py" \
  --dom-threshold "${DOM_THRESHOLD:-120}" \
  --bar-threshold "${BAR_THRESHOLD:-120}" \
  --restart-mode "${WATCHDOG_RESTART_MODE:-auto}"
LOG_DIR="${ROOT_DIR}/logs/strategy_service"
if [[ -d "${ROOT_DIR}/public/logs/strategy_service" ]]; then
  LOG_DIR="${ROOT_DIR}/public/logs/strategy_service"
fi
if [[ -f "${LOG_DIR}/strategy_service.log" ]]; then
  grep -E 'inactivity|stale|refresh|recover' -n "${LOG_DIR}/strategy_service.log" | tail -n 50 || true
fi
