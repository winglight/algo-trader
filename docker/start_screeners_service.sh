#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "screeners-service" \
  "config/screeners_service.env" \
  "scripts/env/generate_screeners_env.py" \
  "8116" \
  "src.screeners.application:create_app" \
  "--factory"
