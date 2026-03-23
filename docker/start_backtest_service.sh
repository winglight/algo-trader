#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "backtest-service" \
  "config/backtest_service.env" \
  "scripts/env/generate_backtest_service_env.py" \
  "${BACKTEST_SERVICE_PORT:-8108}" \
  "src.backtest_service.main:app"
