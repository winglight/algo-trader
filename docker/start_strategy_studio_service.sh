#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f "config/strategy_studio_service.env" ]]; then
  echo "[strategy-studio-service] config/strategy_studio_service.env not found; generating..."
  if ! python scripts/env/generate_strategy_studio_service_env.py --output config/strategy_studio_service.env; then
    echo "[strategy-studio-service] env generation failed; falling back to config/strategy_studio_service.env.example"
    cp config/strategy_studio_service.env.example config/strategy_studio_service.env
  fi
fi

if [[ -f "config/strategy_studio_service.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source config/strategy_studio_service.env
  set +a
fi

exec uvicorn src.strategy_studio_service.application:app --host 0.0.0.0 --port 8112
