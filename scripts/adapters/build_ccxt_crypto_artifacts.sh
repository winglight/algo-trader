#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUTPUT_DIR="${1:-${ROOT_DIR}/dist/adapters/artifacts}"

mkdir -p "${OUTPUT_DIR}"
conda run -n py311 python \
  "${ROOT_DIR}/adapters/scripts/build_verified_artifacts.py" \
  --sdk-path "${ROOT_DIR}/packages/broker-sdk" \
  --output "${OUTPUT_DIR}"

echo "Built CCXT Crypto Paper artifacts in ${OUTPUT_DIR}"
