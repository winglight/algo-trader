#!/usr/bin/env bash
set -euo pipefail

cd /app

if [[ ! -f "config/audit_service.env" ]]; then
  echo "[audit-service] config/audit_service.env not found; generating..."
  if ! python scripts/env/generate_audit_service_env.py --output config/audit_service.env; then
    echo "[audit-service] env generation failed; falling back to config/audit_service.env.example"
    cp config/audit_service.env.example config/audit_service.env
  fi
fi

# Align with other services: load service-specific env file if present.
if [[ -f "config/audit_service.env" ]]; then
  set -a
  # shellcheck source=/dev/null
  source config/audit_service.env
  set +a
fi

exec uvicorn src.audit_service.main:app --host 0.0.0.0 --port 8109
