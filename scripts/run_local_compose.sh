#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMPOSE_BASE="${PROJECT_ROOT}/docker/docker-compose.yml"
TMP_DIR="${PROJECT_ROOT}/docker/tmp"
LOCAL_ENV="${TMP_DIR}/.env.container"
LOCAL_CONFIG_DIR="${TMP_DIR}/config"

# Defaults: automatically rebuild and force recreate containers
DO_BUILD=1
DO_PULL=0
FORCE_RECREATE=1

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Options:
  --build            Build images before (default)
  --no-build         Skip building images
  --pull             Pull base layers when building
  --force-recreate   Force recreate containers (default)
  --no-recreate      Do not force recreate containers
  -h, --help         Show this help
EOF
}

for arg in "$@"; do
  case "$arg" in
    --no-build) DO_BUILD=0 ;;
    --build) DO_BUILD=1 ;;
    --pull) DO_PULL=1 ;;
    --no-recreate) FORCE_RECREATE=0 ;;
    --force-recreate) FORCE_RECREATE=1 ;;
    -h|--help) usage; exit 0 ;;
  esac
done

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

build_images() {
  if [ "$DO_BUILD" -eq 1 ]; then
    echo "Building images (pull=$DO_PULL)"
    if [ "$DO_PULL" -eq 1 ]; then
      docker compose -f "$COMPOSE_BASE" build --pull
    else
      docker compose -f "$COMPOSE_BASE" build
    fi
  else
    echo "Skip image build (--no-build)"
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

  local -a services=(
    "account_service"
    "orders_service"
    "market_data_service"
    "risk_service"
    "strategy_service"
    "optimizer_service"
  )
  for svc in "${services[@]}"; do
    local out_path="${LOCAL_CONFIG_DIR}/${svc}.env"
    local example_path="${PROJECT_ROOT}/config/${svc}.env.example"
    if [ ! -f "$out_path" ] && [ -f "$example_path" ]; then
      cp "$example_path" "$out_path"
      local uname_s
      uname_s="$(uname -s 2>/dev/null || echo)"
      local -a SED_INPLACE
      if echo "$uname_s" | grep -qi "darwin"; then
        SED_INPLACE=(-i '')
      else
        SED_INPLACE=(-i)
      fi
      sed "${SED_INPLACE[@]}" -E 's|(REDIS_URL=)(rediss?://[^@]*@)?[^:/]+:([0-9]+)(/[^\s]*)?|\1\2redis:6379\4|' "$out_path" || true
      sed "${SED_INPLACE[@]}" -E 's|(MARIADB_URL=)([a-z]+://[^@]*@)?[^:/]+:([0-9]+)(/[^\s]*)?|\1\2mariadb:3306\4|' "$out_path" || true
      echo "[local-compose] Fallback copied example for ${svc} -> ${out_path}"
    fi
    if [ ! -f "$out_path" ]; then
      echo "[local-compose] Missing env for ${svc} (no generated file or example)"
    fi
  done

  # Run address replacement on the tmp directory files
  bash "${PROJECT_ROOT}/docker/replace_localhost.sh" "${TMP_DIR}" ".env.container" || true
}

ensure_network
build_images
build_local_env
generate_service_envs

echo "Creating/Recreating stack containers"
if [ "$FORCE_RECREATE" -eq 1 ]; then
  docker compose -f "$COMPOSE_BASE" up -d --no-start --force-recreate
else
  docker compose -f "$COMPOSE_BASE" up -d --no-start
fi

copy_or_warn() {
  local src="$1" dst_container="$2" dst_path="$3"
  if [ ! -f "$src" ]; then
    echo "[local-compose] Source missing: $src (skip)"
    return 0
  fi
  if ! docker ps -a --format '{{.Names}}' | grep -q "^${dst_container}$"; then
    echo "[local-compose] Container missing: $dst_container (skip)"
    return 0
  fi
  docker cp "$src" "${dst_container}:${dst_path}" && echo "[local-compose] Copied $src -> ${dst_container}:${dst_path}"
}

restart_container() {
  local name="$1"
  docker restart "$name" >/dev/null 2>&1 || true
}

# backend API needs root .env
wait_container() {
  local name="$1"
  local tries=30
  while [ $tries -gt 0 ]; do
    if docker ps -a --format '{{.Names}}' | grep -q "^${name}$"; then
      return 0
    fi
    sleep 1
    tries=$((tries-1))
  done
  return 1
}

wait_container "algo-trader-backend" || true
copy_or_warn "$LOCAL_ENV" "algo-trader-backend" "/app/.env"

# service envs into /app/config
wait_container "algo-trader-account" || true
copy_or_warn "${LOCAL_CONFIG_DIR}/account_service.env" "algo-trader-account" "/app/config/account_service.env"
wait_container "algo-trader-orders" || true
copy_or_warn "${LOCAL_CONFIG_DIR}/orders_service.env" "algo-trader-orders" "/app/config/orders_service.env"
wait_container "algo-trader-market-data" || true
copy_or_warn "${LOCAL_CONFIG_DIR}/market_data_service.env" "algo-trader-market-data" "/app/config/market_data_service.env"
wait_container "algo-trader-risk" || true
copy_or_warn "${LOCAL_CONFIG_DIR}/risk_service.env" "algo-trader-risk" "/app/config/risk_service.env"
wait_container "algo-trader-strategy" || true
copy_or_warn "${LOCAL_CONFIG_DIR}/strategy_service.env" "algo-trader-strategy" "/app/config/strategy_service.env"

echo "Starting containers"
docker compose -f "$COMPOSE_BASE" start

echo "Done"