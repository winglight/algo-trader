#!/usr/bin/env bash

# This script updates files in the public directory from their sources in the project.
# It also applies necessary transformations (like replacing localhost with service names)
# to make the configuration suitable for the public containerized environment.

set -e

PROJECT_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PUBLIC_DIR="${PROJECT_ROOT}/public"

echo "Updating public directory files from project sources..."

PUBLIC_CONFIG_EXAMPLES=(
  account_service.env.example
  market_data_service.env.example
  orders_service.env.example
  risk_service.env.example
  sim_service.env.example
  service_watchdog_public.env.example
  strategy_service.env.example
  strategy_spec_service.env.example
)

PUBLIC_STRATEGY_SYNC_FILES=(
  adaptive_threshold.py
  brr_strategy.py
  buy_the_dip.py
  candle.py
  five_minute_momentum.py
  indicator_utils.py
  liquidity_tool.py
  mean_reversion_strategy.py
  orb_dynamic.py
  orb_fvg.py
  templates.py
  vwap_mean_reversion_strategy.py
)

# 1. Update .env.example
echo "Updating public/.env.example from .env.example..."
cp "${PROJECT_ROOT}/.env.example" "${PUBLIC_DIR}/.env.example"

# 2. Update config/*.env.example
echo "Updating public/config/*.env.example from config/*.env.example..."
mkdir -p "${PUBLIC_DIR}/config"
find "${PUBLIC_DIR}/config" -maxdepth 1 -type f -name '*.env.example' -delete
for env_file in "${PUBLIC_CONFIG_EXAMPLES[@]}"; do
  if [ -f "${PROJECT_ROOT}/config/${env_file}" ]; then
    cp "${PROJECT_ROOT}/config/${env_file}" "${PUBLIC_DIR}/config/${env_file}"
  else
    echo "Warning: config/${env_file} not found."
  fi
done

# 3. Keep the curated public SQL schema.
echo "Checking public/algo_trader.sql..."
rm -f "${PUBLIC_DIR}/mariadb_init.sql"
if [ ! -f "${PUBLIC_DIR}/algo_trader.sql" ]; then
  echo "Error: public/algo_trader.sql is missing." >&2
  exit 1
fi

# 4. Apply localhost replacements
# We reuse the logic from docker/replace_localhost.sh but adapted for these specific files
echo "Applying localhost replacements..."

uname_s="$(uname -s 2>/dev/null || echo)"
is_darwin=0
if echo "$uname_s" | grep -qi "darwin"; then
  is_darwin=1
fi

sedi() {
  if [ "$is_darwin" -eq 1 ]; then
    sed -i '' "$@"
  else
    sed -i "$@"
  fi
}

# The public package must never inherit the repository's local development
# setting. Keep this after copying the root template so every package refresh
# produces a production-ready public environment file.
if grep -q '^APP_ENV=' "${PUBLIC_DIR}/.env.example"; then
  sedi 's/^APP_ENV=.*/APP_ENV=prod/' "${PUBLIC_DIR}/.env.example"
else
  printf '\nAPP_ENV=prod\n' >> "${PUBLIC_DIR}/.env.example"
fi

set_public_env_default() {
  local key="$1" value="$2"
  if grep -q "^${key}=" "${PUBLIC_DIR}/.env.example"; then
    sedi "s|^${key}=.*|${key}=${value}|" "${PUBLIC_DIR}/.env.example"
  else
    printf '%s=%s\n' "$key" "$value" >> "${PUBLIC_DIR}/.env.example"
  fi
}

set_public_env_default ATI_IMAGE_TAG latest
set_public_env_default ATI_NETWORK_NAME stack
set_public_env_default ATI_NETWORK_SUBNET 172.21.0.0/16
set_public_env_default ATI_NETWORK_PREFIX 172.21.0
set_public_env_default ATI_CONTAINER_PREFIX algo-trader
set_public_env_default FRONTEND_PORT 5173
set_public_env_default SERVICE_WATCHDOG_PORT 8110
set_public_env_default ATI_IB_GATEWAY_CONTAINER_NAME ib-gateway
set_public_env_default BROKER_RUNNER_IMAGE ghcr.io/winglight/algo-trader/broker-runner-service:latest
set_public_env_default FRONTEND_IMAGE ghcr.io/winglight/algo-trader/frontend:latest
set_public_env_default ALLOW_ANONYMOUS_ACCESS false
set_public_env_default VITE_ALLOW_ANONYMOUS_ACCESS false
set_public_env_default BROKER_RUNNER_PROFILE_REGISTRY_ENABLED true
set_public_env_default BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED true
set_public_env_default BROKER_RUNNER_CREDENTIAL_KEK ''
set_public_env_default BROKER_RUNNER_CREDENTIAL_KEK_VERSION v1
set_public_env_default BROKER_RUNNER_ADMIN_TOKEN ''
set_public_env_default BROKER_RUNNER_CONTROLLED_PROFILES_ENABLED false
set_public_env_default BROKER_RUNNER_PROFILE_STATE_ROOT /app/data/broker-profile-state
set_public_env_default BROKER_RUNNER_INACTIVE_PROFILE_POLL_SECONDS 60
set_public_env_default BROKER_RUNNER_PLUGIN_PATH /app/data/broker-plugins
set_public_env_default BROKER_RUNNER_ENABLED_ADAPTERS sim,ccxt_crypto
set_public_env_default BROKER_RUNNER_DEFAULT_ADAPTER_ID sim
set_public_env_default BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY broker_runner:active_adapter_id
set_public_env_default BROKER_RUNNER_IBKR_PAPER_PROVIDER core
set_public_env_default BROKER_ADAPTER_SWITCH_ENABLED true
set_public_env_default BROKER_ADAPTER_SWITCH_GATE_ENABLED true
set_public_env_default BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED false
set_public_env_default BROKER_ASSET_CAPABILITY_GATE_ENABLED true
set_public_env_default VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED true
set_public_env_default BROKER_RUNNER_ALPACA_API_KEY_ID ''
set_public_env_default BROKER_RUNNER_ALPACA_SECRET_KEY ''
set_public_env_default BROKER_RUNNER_ALPACA_DATA_FEED iex
set_public_env_default BROKER_RUNNER_ALPACA_REQUEST_TIMEOUT_SECONDS 15.0
set_public_env_default BROKER_RUNNER_ALPACA_RECONCILE_LOOKBACK_HOURS 72
set_public_env_default BROKER_RUNNER_ALPACA_MAX_CONCURRENCY 8
set_public_env_default BROKER_RUNNER_ALPACA_STREAM_QUEUE_SIZE 512
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_EXCHANGE_ID okx
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_SANDBOX true
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_LIVE false
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_API_KEY ''
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_SECRET ''
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE ''
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_ALLOWED_SYMBOLS BTC/USDT,ETH/USDT
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_EXECUTION_TARGET_ID okx-spot-demo-paper-1
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_MARKET_DATA_TARGET_ID okx-spot-demo-market-1
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_REQUEST_TIMEOUT_MS 30000
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_ALLOWED_SYMBOLS BTC/USDT:USDT,ETH/USDT:USDT
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_EXECUTION_TARGET_ID okx-perpetual-demo-paper-1
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_MARKET_DATA_TARGET_ID okx-perpetual-demo-market-1
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_POSITION_MODE ONE_WAY
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_MARGIN_MODE ISOLATED
set_public_env_default BROKER_RUNNER_CCXT_CRYPTO_PERPETUAL_FIXED_LEVERAGE 2

# List of files to process
FILES_TO_PROCESS=("${PUBLIC_DIR}/.env.example")
for env_file in "${PUBLIC_CONFIG_EXAMPLES[@]}"; do
  FILES_TO_PROCESS+=("${PUBLIC_DIR}/config/${env_file}")
done

for file in "${FILES_TO_PROCESS[@]}"; do
  if [ -f "$file" ]; then
    echo "Processing $file..."

    # Microservices
    sedi 's|localhost:8000|backend:8000|g' "$file"
    sedi 's|localhost:8100|account-service:8100|g' "$file"
    sedi 's|localhost:8101|orders-service:8101|g' "$file"
    sedi 's|localhost:8102|market-data-service:8102|g' "$file"
    sedi 's|localhost:8103|risk-service:8103|g' "$file"
    sedi 's|localhost:8104|strategy-service:8104|g' "$file"
    sedi 's|localhost:8115|broker-runner-service:8115|g' "$file"
    
    sedi 's|127.0.0.1:8000|backend:8000|g' "$file"
    sedi 's|127.0.0.1:8100|account-service:8100|g' "$file"
    sedi 's|127.0.0.1:8101|orders-service:8101|g' "$file"
    sedi 's|127.0.0.1:8102|market-data-service:8102|g' "$file"
    sedi 's|127.0.0.1:8103|risk-service:8103|g' "$file"
    sedi 's|127.0.0.1:8104|strategy-service:8104|g' "$file"
    sedi 's|127.0.0.1:8115|broker-runner-service:8115|g' "$file"

    # Infrastructure
    sedi 's|localhost:6379|redis:6379|g' "$file"
    sedi 's|localhost:3306|mariadb:3306|g' "$file"
    sedi 's|localhost:4003|ib-gateway:4003|g' "$file"
    sedi 's|localhost:4004|ib-gateway:4004|g' "$file"
    
    sedi 's|127.0.0.1:6379|redis:6379|g' "$file"
    sedi 's|127.0.0.1:3306|mariadb:3306|g' "$file"
    sedi 's|127.0.0.1:4003|ib-gateway:4003|g' "$file"
    sedi 's|127.0.0.1:4004|ib-gateway:4004|g' "$file"

    # IB Gateway Hostname (no port)
    sedi 's|IB_GATEWAY_HOST=localhost|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST=127.0.0.1|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST="localhost"|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST="127.0.0.1"|IB_GATEWAY_HOST=ib-gateway|g' "$file"

    # Specific URL replacements
    sedi '/^MARIADB_URL=/ s|localhost:3306|mariadb:3306|g' "$file"
    sedi '/^MARIADB_URL=/ s|127.0.0.1:3306|mariadb:3306|g' "$file"
    sedi '/^REDIS_URL=/ s|localhost:6379|redis:6379|g' "$file"
    sedi '/^REDIS_URL=/ s|127.0.0.1:6379|redis:6379|g' "$file"

    # Registry Hosts
    sedi 's|^ACCOUNT_SERVICE_REGISTRY_HOST=.*|ACCOUNT_SERVICE_REGISTRY_HOST=account-service|g' "$file"
    sedi 's|^ORDERS_SERVICE_REGISTRY_HOST=.*|ORDERS_SERVICE_REGISTRY_HOST=orders-service|g' "$file"
    sedi 's|^MARKET_DATA_SERVICE_REGISTRY_HOST=.*|MARKET_DATA_SERVICE_REGISTRY_HOST=market-data-service|g' "$file"
    sedi 's|^RISK_SERVICE_REGISTRY_HOST=.*|RISK_SERVICE_REGISTRY_HOST=risk-service|g' "$file"
    sedi 's|^STRATEGY_SERVICE_REGISTRY_HOST=.*|STRATEGY_SERVICE_REGISTRY_HOST=strategy-service|g' "$file"

    # Public package does not expose API docs or cloud gateway overrides.
    sedi '/^[A-Z_]*DOCS_URL=/d' "$file"
    sedi '/^[A-Z_]*REDOC_URL=/d' "$file"
    sedi '/^[A-Z_]*OPENAPI_URL=/d' "$file"
    sedi '/^APP_SERVICE_OPENAPI_ENDPOINTS=/d' "$file"
    sedi '/^APP_SERVICE_OPENAPI_AUTH_HEADER_NAME=/d' "$file"
    sedi '/^APP_SERVICE_OPENAPI_AUTH_HEADER_VALUE=/d' "$file"
    sedi '/^ATI_CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^ATI_CLOUD_GATEWAY_INTERNAL_URL=/d' "$file"
    sedi '/^CLOUD_GATEWAY_INTERNAL_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_STUDIO_BASE_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_CLOUD_BASE_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_CLOUD_SERVICE_SHARED_SECRET=/d' "$file"
    sedi '/^STRATEGY_NEWS_TRADE_SIGNAL_CHANNEL=/d' "$file"
    sedi '/^STRATEGY_PREDICTIVE_/d' "$file"
    sedi '/^VITE_GA_MEASUREMENT_ID=/d' "$file"
    sedi '/^GA_MEASUREMENT_ID=/d' "$file"
    sedi '/^GA_API_SECRET=/d' "$file"
  fi
done

# 5. Update strategies required by the public runtime.
echo "Updating public/strategies from src/strategies..."
SRC_STRATEGIES="${PROJECT_ROOT}/src/strategies"
PUBLIC_STRATEGIES="${PUBLIC_DIR}/strategies"

if [ -d "$PUBLIC_STRATEGIES" ] && [ -d "$SRC_STRATEGIES" ]; then
  mkdir -p "$PUBLIC_STRATEGIES"

  # Remove files that are no longer part of the public runtime package.
  find "$PUBLIC_STRATEGIES" -type d -name '__pycache__' -prune -exec rm -rf {} +
  find "$PUBLIC_STRATEGIES" -type f \
    -not -name '__init__.py' \
    -not -name '.DS_Store' \
    -delete

  # Only copy the curated public strategy subset plus the helper modules they
  # depend on. Do not widen this list from src/strategies automatically.
  for strategy_file in "${PUBLIC_STRATEGY_SYNC_FILES[@]}"; do
    src_file="${SRC_STRATEGIES}/${strategy_file}"
    if [ -f "$src_file" ]; then
      echo "Updating strategies/${strategy_file}..."
      cp "$src_file" "${PUBLIC_STRATEGIES}/${strategy_file}"
    else
      echo "Warning: Source file for strategies/${strategy_file} not found."
    fi
  done
else
  echo "Warning: Strategies directory not found in public or src."
fi

echo "Public directory update complete."
