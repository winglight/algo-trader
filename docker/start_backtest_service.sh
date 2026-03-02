#!/usr/bin/env bash
set -euo pipefail

cd /app

if [[ ! -f ".env" && -f ".env.example" ]]; then
  echo "[backtest-service] .env not found; creating from .env.example"
  cp .env.example .env
fi

if [[ ! -f "config/backtest_service.env" ]]; then
  echo "[backtest-service] config/backtest_service.env not found; generating..."
  if ! python scripts/env/generate_backtest_service_env.py --output config/backtest_service.env; then
    echo "[backtest-service] env generation failed; falling back to config/backtest_service.env.example"
    cp config/backtest_service.env.example config/backtest_service.env
  fi
fi

if [[ -f "/app/docker/replace_localhost.sh" ]]; then
  /app/docker/replace_localhost.sh /app
fi

if [[ -f "config/backtest_service.env" ]]; then
  set -a
  source config/backtest_service.env
  set +a
fi

exec uvicorn src.backtest_service.main:app --host 0.0.0.0 --port "${BACKTEST_SERVICE_PORT:-8108}"
