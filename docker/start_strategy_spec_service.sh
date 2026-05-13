#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "strategy-spec-service" \
  "config/strategy_spec_service.env" \
  "scripts/env/generate_strategy_spec_service_env.py" \
  "8114" \
  "src.strategy_spec_service.application:create_app"
