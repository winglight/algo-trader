#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "agents-service" \
  "config/agents_service.env" \
  "scripts/env/generate_agents_service_env.py" \
  "8113" \
  "src.agents_service.main:app"
