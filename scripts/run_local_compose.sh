#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMPOSE_BASE="${PROJECT_ROOT}/docker/docker-compose.yml"
COMPOSE_LOCAL="${PROJECT_ROOT}/docker/docker-compose.local.yml"
LOCAL_ENV="${PROJECT_ROOT}/docker/.env.local"
LOCAL_CONFIG_DIR="${PROJECT_ROOT}/docker/local-config"

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing required command: $1" >&2
    exit 1
  fi
}

require_cmd docker
require_cmd sed

ensure_network() {
  if ! docker network inspect stack >/dev/null 2>&1; then
    docker network create stack --subnet 172.21.0.0/16 >/dev/null 2>&1 || true
  fi
}

build_local_env() {
  local src_env
  if [ -f "${PROJECT_ROOT}/.env" ]; then
    src_env="${PROJECT_ROOT}/.env"
  else
    src_env="${PROJECT_ROOT}/.env.example"
  fi
  mkdir -p "$(dirname "$LOCAL_ENV")"
  cp "$src_env" "$LOCAL_ENV"

  # cross-platform sed -i handling
  local uname_s
  uname_s="$(uname -s 2>/dev/null || echo)"
  local -a SED_INPLACE
  if echo "$uname_s" | grep -qi "darwin"; then
    SED_INPLACE=(-i '')
  else
    SED_INPLACE=(-i)
  fi

  # Rewrite endpoints to container service names
  sed "${SED_INPLACE[@]}" -e 's|^IB_GATEWAY_HOST=.*|IB_GATEWAY_HOST=ib-gateway|' "$LOCAL_ENV"
  # REDIS_URL host:port → redis:6379  (preserve scheme/userinfo/path)
  sed "${SED_INPLACE[@]}" -E 's|(REDIS_URL=)(rediss?://[^@]*@)?[^:/]+:([0-9]+)(/[^\s]*)?|\1\2redis:6379\4|' "$LOCAL_ENV"
  # MARIADB_URL host:port → mariadb:3306 (preserve scheme/userinfo/path)
  sed "${SED_INPLACE[@]}" -E 's|(MARIADB_URL=)([a-z]+://[^@]*@)?[^:/]+:([0-9]+)(/[^\s]*)?|\1\2mariadb:3306\4|' "$LOCAL_ENV"

  # Service URLs to container names
  sed "${SED_INPLACE[@]}" -e 's|^ACCOUNT_SERVICE_URL=.*|ACCOUNT_SERVICE_URL=http://account-service:8100|' "$LOCAL_ENV"
  sed "${SED_INPLACE[@]}" -e 's|^ORDERS_SERVICE_URL=.*|ORDERS_SERVICE_URL=http://orders-service:8101|' "$LOCAL_ENV"
  sed "${SED_INPLACE[@]}" -e 's|^MARKET_DATA_SERVICE_URL=.*|MARKET_DATA_SERVICE_URL=http://market-data-service:8102|' "$LOCAL_ENV"
  sed "${SED_INPLACE[@]}" -e 's|^RISK_SERVICE_URL=.*|RISK_SERVICE_URL=http://risk-service:8103|' "$LOCAL_ENV"
  sed "${SED_INPLACE[@]}" -e 's|^STRATEGY_SERVICE_URL=.*|STRATEGY_SERVICE_URL=http://strategy-service:8104|' "$LOCAL_ENV"
  sed "${SED_INPLACE[@]}" -e 's|^OPTIMIZER_SERVICE_URL=.*|OPTIMIZER_SERVICE_URL=http://optimizer-service:8105|' "$LOCAL_ENV" || true
}

generate_service_envs() {
  mkdir -p "$LOCAL_CONFIG_DIR"
  local pybin="python3"
  command -v "$pybin" >/dev/null 2>&1 || pybin=python
  "$pybin" "${PROJECT_ROOT}/scripts/generate_account_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/account_service.env" >/dev/null 2>&1 || true
  "$pybin" "${PROJECT_ROOT}/scripts/generate_orders_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/orders_service.env" >/dev/null 2>&1 || true
  "$pybin" "${PROJECT_ROOT}/scripts/generate_market_data_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/market_data_service.env" >/dev/null 2>&1 || true
  "$pybin" "${PROJECT_ROOT}/scripts/generate_risk_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/risk_service.env" >/dev/null 2>&1 || true
  "$pybin" "${PROJECT_ROOT}/scripts/generate_strategy_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/strategy_service.env" >/dev/null 2>&1 || true
  "$pybin" "${PROJECT_ROOT}/scripts/generate_optimizer_env.py" --overwrite --output "${LOCAL_CONFIG_DIR}/optimizer_service.env" >/dev/null 2>&1 || true
}

ensure_network
build_local_env
generate_service_envs

echo "Starting local stack with overlay config and env"
docker compose -f "$COMPOSE_BASE" -f "$COMPOSE_LOCAL" up -d
echo "Done"