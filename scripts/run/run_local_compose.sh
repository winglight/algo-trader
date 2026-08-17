#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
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

compose_cmd() {
  docker compose -f "$COMPOSE_BASE" "$@"
}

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
      compose_cmd build --pull
    else
      compose_cmd build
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
  bash "${PROJECT_ROOT}/docker/replace_localhost.sh" "${TMP_DIR}" ".env.container" || true
}

generate_service_envs() {
  local generators=(
    generate_broker_runner_env.py
    generate_audit_service_env.py
    generate_account_env.py
    generate_orders_env.py
    generate_market_data_env.py
    generate_risk_env.py
    generate_sim_env.py
    generate_strategy_env.py
    generate_service_watchdog_env.py
    generate_strategy_spec_service_env.py
    generate_ai_model_ops_env.py
    generate_news_service_env.py
    generate_optimizer_env.py
  )
  if command -v conda >/dev/null 2>&1 \
    && conda run -n py311 python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    conda run -n py311 python "${PROJECT_ROOT}/scripts/env/generate_all_envs.sh" --output-dir "${TMP_DIR}" \
      "${generators[@]}"
  else
    local pybin=""
    local candidate
    for candidate in "${ENV_GEN_PYTHON:-}" python3.13 python3.12 python3.11 python3 python; do
      [ -n "$candidate" ] || continue
      command -v "$candidate" >/dev/null 2>&1 || continue
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
        pybin="$candidate"
        break
      fi
    done
    if [ -n "$pybin" ]; then
      "$pybin" "${PROJECT_ROOT}/scripts/env/generate_all_envs.sh" --output-dir "${TMP_DIR}" \
        "${generators[@]}"
    else
      echo "No host Python 3.11+ found; generating service configuration inside the backend image"
      compose_cmd run --rm --no-deps --entrypoint python backend \
        scripts/env/generate_all_envs.sh --output-dir /app/docker/tmp \
        "${generators[@]}"
    fi
  fi
  mkdir -p "${LOCAL_CONFIG_DIR}"
  local examples=(
    broker_runner_service.env
    ai_model_ops_service.env
    news_service.env
    audit_service.env
    account_service.env
    orders_service.env
    market_data_service.env
    risk_service.env
    sim_service.env
    strategy_service.env
    strategy_spec_service.env
    optimizer_service.env
    service_watchdog.env
  )
  for name in "${examples[@]}"; do
    local out_path="${LOCAL_CONFIG_DIR}/${name}"
    local example_path="${PROJECT_ROOT}/config/${name}.example"
    if [ ! -f "$out_path" ] && [ -f "$example_path" ]; then
      cp "$example_path" "$out_path" || true
    fi
  done
  bash "${PROJECT_ROOT}/docker/replace_localhost.sh" "${TMP_DIR}" ".env.container" || true
}

ensure_network
build_images
build_local_env
generate_service_envs

echo "Creating/Recreating stack containers"
if [ "$FORCE_RECREATE" -eq 1 ]; then
  compose_cmd up -d --no-start --force-recreate
else
  compose_cmd up -d --no-start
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
copy_or_warn "${LOCAL_ENV}" "algo-trader-backend" "/app/.env"

# Broker Runner uses the same root cross-service gates plus its dedicated
# profile configuration. Keep this in the same generation/copy path as every
# other managed service.
wait_container "algo-trader-broker-runner" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-broker-runner" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/broker_runner_service.env" "algo-trader-broker-runner" "/app/config/broker_runner_service.env"

# service envs into /app/config
wait_container "algo-trader-account" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-account" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/account_service.env" "algo-trader-account" "/app/config/account_service.env"
wait_container "algo-trader-orders" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-orders" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/orders_service.env" "algo-trader-orders" "/app/config/orders_service.env"
wait_container "algo-trader-market-data" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-market-data" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/market_data_service.env" "algo-trader-market-data" "/app/config/market_data_service.env"
wait_container "algo-trader-risk" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-risk" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/risk_service.env" "algo-trader-risk" "/app/config/risk_service.env"
docker exec algo-trader-risk /bin/sh -lc \
  'if [ -f /app/config/risk_service.env ]; then
     sed -i "s|^RISK_MARKET_DATA_BASE_URL=.*|RISK_MARKET_DATA_BASE_URL=\"http://market-data-service:8102\"|" /app/config/risk_service.env;
   fi' >/dev/null 2>&1 || true
wait_container "algo-trader-sim" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-sim" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/sim_service.env" "algo-trader-sim" "/app/config/sim_service.env"
wait_container "algo-trader-strategy" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-strategy" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/strategy_service.env" "algo-trader-strategy" "/app/config/strategy_service.env"
wait_container "algo-trader-audit" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-audit" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/audit_service.env" "algo-trader-audit" "/app/config/audit_service.env"
wait_container "algo-trader-strategy-spec" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-strategy-spec" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/strategy_spec_service.env" "algo-trader-strategy-spec" "/app/config/strategy_spec_service.env"
wait_container "algo-trader-screeners" || true
copy_or_warn "${LOCAL_ENV}" "algo-trader-screeners" "/app/.env"
copy_or_warn "${LOCAL_CONFIG_DIR}/screeners_service.env" "algo-trader-screeners" "/app/config/screeners_service.env"

echo "Starting containers"
compose_cmd start

echo "Done"
