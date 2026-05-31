#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIDDLE_ENV_PATH="${ROOT_DIR}/public/middle/.env"
MIDDLE_COMPOSE_PATH="${ROOT_DIR}/public/middle/docker-compose.yml"
ROOT_ENV_PATH="${ROOT_DIR}/.env"
ENV_GENERATOR_PATH="${ROOT_DIR}/scripts/env/generate_all_envs.sh"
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
    TARGET_PORT="4004"
    TARGET_USER_KEY="TWS_USERID"
    TARGET_PASSWORD_KEY="TWS_PASSWORD"
    ;;
  live)
    TARGET_PORT="4003"
    TARGET_USER_KEY="TWS_REAL_USERID"
    TARGET_PASSWORD_KEY="TWS_REAL_PASSWORD"
    ;;
  *)
    echo "Unsupported mode: ${MODE}" >&2
    usage
    exit 1
    ;;
esac

if [[ ! -f "${MIDDLE_ENV_PATH}" ]]; then
  echo "Missing ${MIDDLE_ENV_PATH}" >&2
  exit 1
fi

if [[ ! -f "${MIDDLE_COMPOSE_PATH}" ]]; then
  echo "Missing ${MIDDLE_COMPOSE_PATH}" >&2
  exit 1
fi

if [[ ! -f "${ROOT_ENV_PATH}" ]]; then
  echo "Missing ${ROOT_ENV_PATH}" >&2
  exit 1
fi

read_env_value() {
  local file_path="$1"
  local key="$2"
  local line

  line="$(grep -E "^${key}=" "${file_path}" | head -n 1 || true)"
  if [[ -z "${line}" ]]; then
    return 1
  fi

  line="${line#*=}"
  if [[ "${line}" =~ ^\".*\"$ || "${line}" =~ ^\'.*\'$ ]]; then
    line="${line:1:${#line}-2}"
  fi
  printf '%s' "${line}"
}

for required_key in TWS_USERID TWS_PASSWORD TWS_REAL_USERID TWS_REAL_PASSWORD; do
  if [[ -z "$(read_env_value "${MIDDLE_ENV_PATH}" "${required_key}" || true)" ]]; then
    echo "Missing required key in ${MIDDLE_ENV_PATH}: ${required_key}" >&2
    exit 1
  fi
done

run_cmd() {
  echo "\$ $*"
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    "$@"
  fi
}

replace_compose_env_ref() {
  local file_path="$1"
  local compose_key="$2"
  local target_env_key="$3"
  local tmp_file

  tmp_file="$(mktemp)"
  awk -v compose_key="${compose_key}" -v target_env_key="${target_env_key}" '
    {
      pattern = "^[[:space:]]+" compose_key ": \\$\\{[^}]+\\}$"
      if ($0 ~ pattern) {
        sub(/\$\{[^}]+\}/, "${" target_env_key "}")
      }
      print
    }
  ' "${file_path}" > "${tmp_file}"
  mv "${tmp_file}" "${file_path}"
}

upsert_env_key() {
  local file_path="$1"
  local key="$2"
  local value="$3"

  if grep -q "^${key}=" "${file_path}"; then
    perl -0pi -e "s#^\\Q${key}\\E=.*#${key}=${value}#m" "${file_path}"
  else
    printf '\n%s=%s\n' "${key}" "${value}" >> "${file_path}"
  fi
}

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "Switching IB mode to ${MODE}"
  echo "- IB credentials source: ${TARGET_USER_KEY}/${TARGET_PASSWORD_KEY}"
  echo "- IB gateway port: ${TARGET_PORT}"
  if ! grep -q "^TRADING_MODE=${MODE}$" "${MIDDLE_ENV_PATH}"; then
    echo "- Would update public/middle/.env: TRADING_MODE"
  fi
  if ! grep -q "^IB_GATEWAY_PORT=${TARGET_PORT}$" "${ROOT_ENV_PATH}"; then
    echo "- Would update .env: IB_GATEWAY_PORT"
  fi
  if ! grep -q "^      TWS_USERID: \${${TARGET_USER_KEY}}$" "${MIDDLE_COMPOSE_PATH}"; then
    echo "- Would update public/middle/docker-compose.yml: TWS_USERID"
  fi
  if ! grep -q "^      TWS_PASSWORD: \${${TARGET_PASSWORD_KEY}}$" "${MIDDLE_COMPOSE_PATH}"; then
    echo "- Would update public/middle/docker-compose.yml: TWS_PASSWORD"
  fi
else
  echo "Switching IB mode to ${MODE}"
  echo "- IB credentials source: ${TARGET_USER_KEY}/${TARGET_PASSWORD_KEY}"
  echo "- IB gateway port: ${TARGET_PORT}"

  replace_compose_env_ref "${MIDDLE_COMPOSE_PATH}" "TWS_USERID" "${TARGET_USER_KEY}"
  replace_compose_env_ref "${MIDDLE_COMPOSE_PATH}" "TWS_PASSWORD" "${TARGET_PASSWORD_KEY}"

  upsert_env_key "${MIDDLE_ENV_PATH}" "TRADING_MODE" "${MODE}"
  upsert_env_key "${ROOT_ENV_PATH}" "IB_GATEWAY_PORT" "${TARGET_PORT}"
fi

run_cmd docker compose -f "${MIDDLE_COMPOSE_PATH}" restart ib-gateway
run_cmd python "${ENV_GENERATOR_PATH}"
run_cmd docker compose -f "${MAIN_COMPOSE_PATH}" restart
