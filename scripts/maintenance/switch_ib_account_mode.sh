#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BROKER_RUNNER_ENV_PATH="${ROOT_DIR}/config/broker_runner_service.env"
MAIN_COMPOSE_PATH="${ROOT_DIR}/docker/docker-compose.yml"

usage() {
  cat <<'EOF'
Usage:
  ./scripts/maintenance/switch_ib_account_mode.sh <paper|live> [--dry-run] [--clear-redis-cache]
EOF
}

MODE="${1:-}"
DRY_RUN=0
CLEAR_REDIS_CACHE=0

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
    --clear-redis-cache)
      CLEAR_REDIS_CACHE=1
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
    ;;
  live)
    TARGET_PORT="4003"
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

clear_redis_market_cache() {
  local env_file="${ROOT_DIR}/.env"
  echo "\$ clear Redis market data cache keys"
  if [[ "${DRY_RUN}" -eq 0 ]]; then
    python - "${env_file}" <<'PY'
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

env_path = Path(sys.argv[1])
redis_url = os.environ.get("REDIS_URL", "")
if env_path.exists():
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("REDIS_URL="):
            redis_url = line.split("=", 1)[1].strip().strip('"').strip("'")
            break
if not redis_url:
    raise SystemExit("REDIS_URL is not configured; cannot clear Redis market cache")

parsed = urlparse(redis_url)
host = parsed.hostname or "127.0.0.1"
if host in {"redis", "localhost"}:
    host = "127.0.0.1"
port = str(parsed.port or 6379)
password = parsed.password or ""
db = (parsed.path or "/0").strip("/") or "0"

patterns = (
    "market:history_cache:*",
)

base_cmd = ["redis-cli", "-h", host, "-p", port, "-n", db]
if password:
    base_cmd.extend(["-a", password])

deleted = 0
for pattern in patterns:
    scan = subprocess.run(
        [*base_cmd, "--scan", "--pattern", pattern],
        check=True,
        capture_output=True,
        text=True,
    )
    keys = [line for line in scan.stdout.splitlines() if line]
    for index in range(0, len(keys), 200):
        batch = keys[index : index + 200]
        if not batch:
            continue
        subprocess.run([*base_cmd, "DEL", *batch], check=True)
        deleted += len(batch)
print(f"Deleted {deleted} Redis market cache keys")
PY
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
  if [[ "${CLEAR_REDIS_CACHE}" -eq 1 ]]; then
    echo "- Would clear Redis market data cache keys"
  fi
  echo "- Would request watchdog restart for broker-runner and market-data"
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

if [[ "${CLEAR_REDIS_CACHE}" -eq 1 ]]; then
  clear_redis_market_cache
fi
WATCHDOG_URL="${SERVICE_WATCHDOG_URL:-http://127.0.0.1:8110}"
request_watchdog_restart() {
  local service_name="$1"
  run_cmd curl -fsS -X POST \
    -H "Content-Type: application/json" \
    -d "{\"reason\":\"switch_ib_account_mode:${MODE}\",\"source\":\"maintenance:switch_ib_account_mode\"}" \
    "${WATCHDOG_URL%/}/watchdog/actions/services/${service_name}/restart" >/dev/null
}

request_watchdog_restart "broker-runner"
request_watchdog_restart "market-data"
