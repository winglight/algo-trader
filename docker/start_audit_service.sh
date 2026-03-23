#!/usr/bin/env bash
set -euo pipefail

exec /app/docker/start_managed_service.sh \
  "audit-service" \
  "config/audit_service.env" \
  "scripts/env/generate_audit_service_env.py" \
  "8109" \
  "src.audit_service.main:app"
