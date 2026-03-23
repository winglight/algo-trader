#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "strategy-studio-service" \
  "config/strategy_studio_service.env" \
  "scripts/env/generate_strategy_studio_service_env.py" \
  "8112" \
  "src.strategy_studio_service.application:app"
