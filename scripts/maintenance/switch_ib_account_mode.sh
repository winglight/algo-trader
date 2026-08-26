#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BROKER_RUNNER_ENV_PATH="${ROOT_DIR}/config/broker_runner_service.env"
MAIN_COMPOSE_PATH="${ROOT_DIR}/docker/docker-compose.yml"

usage() {
  cat <<'EOF'
Usage:
  ./scripts/maintenance/switch_ib_account_mode.sh <paper|live> [--dry-run] [--clear-redis-cache]

The broker-runner container is recreated so Docker Compose reloads the updated
env_file. After it becomes healthy, market-data is recreated to reconnect its
long-lived IB subscriptions.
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

compose_cmd() {
  run_cmd docker compose -f "${MAIN_COMPOSE_PATH}" "$@"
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

  # Keep the replacement on the same filesystem for an atomic rename, and
  # preserve the env file's ownership/mode instead of inheriting mktemp's 0600.
  tmp_file="$(mktemp "${file_path}.tmp.XXXXXX")"
  cp -p "${file_path}" "${tmp_file}"
  grep -v -E "^${key}=" "${file_path}" > "${tmp_file}" || true
  printf '%s=%s\n' "${key}" "${value}" >> "${tmp_file}"
  mv "${tmp_file}" "${file_path}"
}

COMPOSE_WAIT_TIMEOUT="${COMPOSE_WAIT_TIMEOUT:-120}"
if ! [[ "${COMPOSE_WAIT_TIMEOUT}" =~ ^[1-9][0-9]*$ ]]; then
  echo "COMPOSE_WAIT_TIMEOUT must be a positive integer" >&2
  exit 1
fi

if [[ "${DRY_RUN}" -eq 0 ]]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "Missing required command: docker" >&2
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    echo "Docker Compose v2 is required (docker compose)" >&2
    exit 1
  fi
  if ! docker compose -f "${MAIN_COMPOSE_PATH}" config --quiet; then
    echo "Invalid Docker Compose configuration: ${MAIN_COMPOSE_PATH}" >&2
    exit 1
  fi
fi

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
  echo "- Would recreate and wait for broker-runner-service"
  echo "- Would recreate and wait for market-data-service"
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

# A Docker/watchdog restart preserves the container's original environment and
# therefore does not reload config/broker_runner_service.env. Recreate each
# consumer in dependency order so the selected IB port actually takes effect.
compose_cmd up -d --no-deps --force-recreate --wait \
  --wait-timeout "${COMPOSE_WAIT_TIMEOUT}" broker-runner-service
compose_cmd up -d --no-deps --force-recreate --wait \
  --wait-timeout "${COMPOSE_WAIT_TIMEOUT}" market-data-service

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "Dry run complete; IB account mode was not changed"
else
  echo "IB account mode switched to ${MODE} (ib-gateway:${TARGET_PORT})"
fi
