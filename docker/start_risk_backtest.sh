#!/usr/bin/env bash
set -euo pipefail

cd /app

if [[ ! -f ".env" && -f ".env.example" ]]; then
  echo "[risk-backtest] .env not found; creating from .env.example"
  cp .env.example .env
fi

if [[ ! -f "config/risk_service_backtest.env" ]]; then
  echo "[risk-backtest] config/risk_service_backtest.env not found; using example"
  cp config/risk_service_backtest.env.example config/risk_service_backtest.env
fi

if [[ -f "/app/docker/replace_localhost.sh" ]]; then
  /app/docker/replace_localhost.sh /app
fi

if [[ -f "config/risk_service_backtest.env" ]]; then
  set -a
  source config/risk_service_backtest.env
  set +a
fi

exec uvicorn src.risk_service.application:create_app --factory --host 0.0.0.0 --port "${RISK_SERVICE_PORT:-8103}"
