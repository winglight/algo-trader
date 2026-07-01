#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BROKER_RUNNER_ENV_PATH="${ROOT_DIR}/config/broker_runner_service.env"
MAIN_COMPOSE_PATH="${ROOT_DIR}/docker/docker-compose.yml"

usage() {
  cat <<'EOF'
Usage:
  ./scripts/maintenance/switch_ib_account_mode.sh <paper|live> [--dry-run]
EOF
}

MODE="${1:-}"
DRY_RUN=0

if [[ "${MODE}" == "--dry-run" || -z "${MODE}" ]]; then
  usage
  exit 1
fi

shift || true

while (($# > 0)); do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      ;;
    *)
      echo "Unsupported argument: $1" >&2
      usage
      exit 1
      ;;
  esac
  shift
done

case "${MODE}" in
  paper)
    TARGET_PORT="4002"
    ;;
  live)
    TARGET_PORT="4001"
    ;;
  *)
    echo "Unsupported mode: ${MODE}" >&2
    usage
    exit 1
    ;;
esac

if [[ ! -f "${BROKER_RUNNER_ENV_PATH}" ]]; then
  echo "Missing ${BROKER_RUNNER_ENV_PATH}" >&2
  exit 1
fi

run_cmd() {
  echo "\$ $*"
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    "$@"
  fi
}

upsert_env_key() {
  local file_path="$1"
  local key="$2"
  local value="$3"
  local tmp_file

  tmp_file="$(mktemp)"
  grep -v -E "^${key}=" "${file_path}" > "${tmp_file}" || true
  printf '%s=%s\n' "${key}" "${value}" >> "${tmp_file}"
  mv "${tmp_file}" "${file_path}"
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "Switching broker runner IB adapter mode to ${MODE}"
  echo "- Would update config/broker_runner_service.env only"
  echo "- BROKER_RUNNER_ADAPTER_ENTRYPOINT=\"src.broker_adapters.ibkr_paper:create_adapter\""
  echo "- BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway"
  echo "- BROKER_RUNNER_IB_GATEWAY_PORT=${TARGET_PORT}"
  echo "- BROKER_RUNNER_IB_CLIENT_ID=40"
  echo "- BROKER_RUNNER_IB_ACCOUNT=\"\""
else
  echo "Switching broker runner IB adapter mode to ${MODE}"
  echo "- Updating config/broker_runner_service.env only"
  echo "- IB gateway host: ib-gateway"
  echo "- IB gateway port: ${TARGET_PORT}"

  upsert_env_key "${BROKER_RUNNER_ENV_PATH}" "BROKER_RUNNER_ADAPTER_ENTRYPOINT" "\"src.broker_adapters.ibkr_paper:create_adapter\""
  upsert_env_key "${BROKER_RUNNER_ENV_PATH}" "BROKER_RUNNER_IB_GATEWAY_HOST" "ib-gateway"
  upsert_env_key "${BROKER_RUNNER_ENV_PATH}" "BROKER_RUNNER_IB_GATEWAY_PORT" "${TARGET_PORT}"
  upsert_env_key "${BROKER_RUNNER_ENV_PATH}" "BROKER_RUNNER_IB_CLIENT_ID" "40"
  upsert_env_key "${BROKER_RUNNER_ENV_PATH}" "BROKER_RUNNER_IB_ACCOUNT" "\"\""
fi

run_cmd docker compose -f "${MAIN_COMPOSE_PATH}" restart broker-runner-service
