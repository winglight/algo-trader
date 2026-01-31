#!/usr/bin/env bash

# This script updates files in the public directory from their sources in the project.
# It also applies necessary transformations (like replacing localhost with service names)
# to make the configuration suitable for the public containerized environment.

set -e

PROJECT_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PUBLIC_DIR="${PROJECT_ROOT}/public"

echo "Updating public directory files from project sources..."

# 1. Update .env.example
echo "Updating public/.env.example from .env.example..."
cp "${PROJECT_ROOT}/.env.example" "${PUBLIC_DIR}/.env.example"

# 2. Update config/*.env.example
echo "Updating public/config/*.env.example from config/*.env.example..."
mkdir -p "${PUBLIC_DIR}/config"
cp "${PROJECT_ROOT}/config/"*.env.example "${PUBLIC_DIR}/config/"

# 3. Update mariadb_init.sql
echo "Updating public/mariadb_init.sql from data/mariadb_init.sql..."
if [ -f "${PROJECT_ROOT}/data/mariadb_init.sql" ]; then
  cp "${PROJECT_ROOT}/data/mariadb_init.sql" "${PUBLIC_DIR}/mariadb_init.sql"
else
  echo "Warning: data/mariadb_init.sql not found."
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

# List of files to process
FILES_TO_PROCESS="${PUBLIC_DIR}/.env.example ${PUBLIC_DIR}/config/*.env.example"

for file in $FILES_TO_PROCESS; do
  if [ -f "$file" ]; then
    echo "Processing $file..."

    # Microservices
    sedi 's|localhost:8000|backend:8000|g' "$file"
    sedi 's|localhost:8100|account-service:8100|g' "$file"
    sedi 's|localhost:8101|orders-service:8101|g' "$file"
    sedi 's|localhost:8102|market-data-service:8102|g' "$file"
    sedi 's|localhost:8103|risk-service:8103|g' "$file"
    sedi 's|localhost:8104|strategy-service:8104|g' "$file"
    sedi 's|localhost:8105|optimizer-service:8105|g' "$file"
    
    sedi 's|127.0.0.1:8000|backend:8000|g' "$file"
    sedi 's|127.0.0.1:8100|account-service:8100|g' "$file"
    sedi 's|127.0.0.1:8101|orders-service:8101|g' "$file"
    sedi 's|127.0.0.1:8102|market-data-service:8102|g' "$file"
    sedi 's|127.0.0.1:8103|risk-service:8103|g' "$file"
    sedi 's|127.0.0.1:8104|strategy-service:8104|g' "$file"
    sedi 's|127.0.0.1:8105|optimizer-service:8105|g' "$file"

    # Infrastructure
    sedi 's|localhost:6379|redis:6379|g' "$file"
    sedi 's|localhost:3306|mariadb:3306|g' "$file"
    sedi 's|localhost:4001|ib-gateway:4001|g' "$file"
    sedi 's|localhost:4002|ib-gateway:4002|g' "$file"
    
    sedi 's|127.0.0.1:6379|redis:6379|g' "$file"
    sedi 's|127.0.0.1:3306|mariadb:3306|g' "$file"
    sedi 's|127.0.0.1:4001|ib-gateway:4001|g' "$file"
    sedi 's|127.0.0.1:4002|ib-gateway:4002|g' "$file"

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
    sedi 's|^OPTIMIZER_SERVICE_REGISTRY_HOST=.*|OPTIMIZER_SERVICE_REGISTRY_HOST=optimizer-service|g' "$file"
  fi
done

# 5. Update strategies (only existing files)
echo "Updating public/strategies from src/strategies (only existing files)..."
SRC_STRATEGIES="${PROJECT_ROOT}/src/strategies"
PUBLIC_STRATEGIES="${PUBLIC_DIR}/strategies"

if [ -d "$PUBLIC_STRATEGIES" ] && [ -d "$SRC_STRATEGIES" ]; then
  # Use find to handle files in subdirectories if they exist, though currently structure seems flat.
  # Using find . -type f avoids issues with shell globbing if no files match.
  (
    cd "$PUBLIC_STRATEGIES"
    find . -type f -not -path '*/__pycache__/*' -not -name '*.pyc' -not -name '.DS_Store' | while read -r file; do
        # remove leading ./
        rel_path="${file#./}"
        src_file="${SRC_STRATEGIES}/${rel_path}"
        if [ -f "$src_file" ]; then
            echo "Updating strategies/${rel_path}..."
            cp "$src_file" "${PUBLIC_STRATEGIES}/${rel_path}"
        else
            echo "Warning: Source file for strategies/${rel_path} not found in src/strategies, skipping."
        fi
    done
  )
else
  echo "Warning: Strategies directory not found in public or src."
fi

echo "Public directory update complete."
