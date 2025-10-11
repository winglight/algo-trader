#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

SCRIPTS=(
  "generate_account_env.py"
  "generate_market_data_env.py"
  "generate_optimizer_env.py"
  "generate_orders_env.py"
  "generate_risk_env.py"
  "generate_strategy_env.py"
)

for script in "${SCRIPTS[@]}"; do
  echo "Running ${script}..."
  python3 "${SCRIPT_DIR}/${script}" --overwrite
done

echo "Environment files generated in ${PROJECT_ROOT}/config"
