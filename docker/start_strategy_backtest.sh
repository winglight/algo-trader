#!/usr/bin/env bash
set -euo pipefail

cd /app

if [[ ! -f ".env" && -f ".env.example" ]]; then
  echo "[strategy-backtest] .env not found; creating from .env.example"
  cp .env.example .env
fi

if [[ ! -f "config/strategy_service_backtest.env" ]]; then
  echo "[strategy-backtest] config/strategy_service_backtest.env not found; generating..."
  if ! python scripts/env/generate_strategy_service_backtest_env.py --output config/strategy_service_backtest.env; then
    echo "[strategy-backtest] env generation failed; falling back to config/strategy_service_backtest.env.example"
    cp config/strategy_service_backtest.env.example config/strategy_service_backtest.env
  fi
fi

if [[ -f "/app/docker/replace_localhost.sh" ]]; then
  /app/docker/replace_localhost.sh /app
fi

if [[ -f "config/strategy_service_backtest.env" ]]; then
  set -a
  source config/strategy_service_backtest.env
  set +a
fi

exec uvicorn src.strategy_service.application:create_app --factory --host 0.0.0.0 --port "${STRATEGY_SERVICE_PORT:-8204}"
