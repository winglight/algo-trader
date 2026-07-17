#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 5 ]]; then
  echo "usage: $0 <service-label> <env-path> <generator-script> <port> <uvicorn-app> [extra-uvicorn-args...]" >&2
  exit 1
fi

SERVICE_LABEL="$1"
ENV_PATH="$2"
GENERATOR_SCRIPT="$3"
PORT="$4"
UVICORN_APP="$5"
shift 5

load_env_file() {
  local env_path="$1"
  [ -z "$env_path" ] && return 0
  [ ! -f "$env_path" ] && return 0
  local line key value trimmed
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    trimmed="${line#"${line%%[![:space:]]*}"}"
    trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
    [ -z "$trimmed" ] && continue
    case "$trimmed" in
      \#*) continue ;;
    esac
    if [ "${trimmed#export }" != "$trimmed" ]; then
      trimmed="${trimmed#export }"
    fi
    if [ "${trimmed#*=}" = "$trimmed" ]; then
      continue
    fi
    key="${trimmed%%=*}"
    value="${trimmed#*=}"
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ "$value" != \"* && "$value" != \'* ]]; then
      value="${value%%\ #*}"
    fi
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then
      if [ "${#value}" -ge 2 ]; then
        value="${value:1:${#value}-2}"
      else
        value=""
      fi
    elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
      if [ "${#value}" -ge 2 ]; then
        value="${value:1:${#value}-2}"
      else
        value=""
      fi
    fi
    if [ -n "$key" ]; then
      export "$key=$value"
    fi
  done <"$env_path"
}

redis_url_with_db() {
  local url="$1"
  local db="$2"
  local base query
  if [[ "$url" == *\?* ]]; then
    base="${url%%\?*}"
    query="?${url#*\?}"
  else
    base="$url"
    query=""
  fi
  if [[ "$base" == */[0-9]* ]]; then
    base="${base%/*}/${db}"
  else
    base="${base%/}/${db}"
  fi
  printf '%s%s' "$base" "$query"
}

cd /app
export PYTHONPATH="/app/packages/broker-sdk/src:/app:/app/src${PYTHONPATH:+:${PYTHONPATH}}"

if [[ "${CLOUD_MANAGED_SERVICE:-0}" == "1" ]]; then
  if [[ -z "${CLOUD_REDIS_URL:-}" ]]; then
    echo "[${SERVICE_LABEL}] CLOUD_REDIS_URL is required for Cloud-managed services" >&2
    exit 2
  fi
  if [[ -z "${CLOUD_MARIADB_URL:-}" ]]; then
    echo "[${SERVICE_LABEL}] CLOUD_MARIADB_URL is required for Cloud-managed services" >&2
    exit 2
  fi
fi

if [[ -n "${CLOUD_REDIS_URL:-}" ]]; then
  export REDIS_URL="${CLOUD_REDIS_URL}"
fi
if [[ -n "${CLOUD_MARIADB_URL:-}" ]]; then
  export MARIADB_URL="${CLOUD_MARIADB_URL}"
fi
if [[ -n "${REDIS_URL:-}" ]]; then
  REDIS_URL="${REDIS_URL//127.0.0.1/host.docker.internal}"
  REDIS_URL="${REDIS_URL//localhost/host.docker.internal}"
  export REDIS_URL
fi
if [[ "${SERVICE_LABEL}" == "strategy-studio-service" && -z "${STRATEGY_STUDIO_REDIS_URL:-}" && -n "${REDIS_URL:-}" ]]; then
  STRATEGY_STUDIO_REDIS_URL="$(redis_url_with_db "${REDIS_URL}" "2")"
  export STRATEGY_STUDIO_REDIS_URL
fi
if [[ -n "${MARIADB_URL:-}" ]]; then
  MARIADB_URL="${MARIADB_URL//127.0.0.1/host.docker.internal}"
  MARIADB_URL="${MARIADB_URL//localhost/host.docker.internal}"
  export MARIADB_URL
fi

declare -A PRESERVED_ENV=()
while IFS='=' read -r name value; do
  case "${name}" in
    PWD|OLDPWD|SHLVL|_)
      continue
      ;;
  esac
  if [[ "${name}" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
    PRESERVED_ENV["${name}"]="${value}"
  fi
done < <(env)

if [[ "${SERVICE_LABEL}" != "strategy-studio-service" && ! -f ".env" && -f ".env.example" ]]; then
  echo "[${SERVICE_LABEL}] .env not found; creating from .env.example"
  cp .env.example .env
fi

if [[ ! -f "${ENV_PATH}" ]]; then
  echo "[${SERVICE_LABEL}] ${ENV_PATH} not found; generating..."
  if ! python "${GENERATOR_SCRIPT}" --output "${ENV_PATH}"; then
    echo "[${SERVICE_LABEL}] env generation failed; falling back to ${ENV_PATH}.example"
    cp "${ENV_PATH}.example" "${ENV_PATH}"
  fi
fi

if [[ "${START_MANAGED_SERVICE_SKIP_LOCALHOST_REPLACE:-0}" != "1" && -f "/app/docker/replace_localhost.sh" ]]; then
  /app/docker/replace_localhost.sh /app || true
fi

if [[ -f "${ENV_PATH}" ]]; then
  if [[ "${SERVICE_LABEL}" != "strategy-studio-service" && -f ".env" ]]; then
    load_env_file ".env"
  fi
  load_env_file "${ENV_PATH}"
  for name in "${!PRESERVED_ENV[@]}"; do
    export "${name}=${PRESERVED_ENV[$name]}"
  done
fi

exec uvicorn "${UVICORN_APP}" --host 0.0.0.0 --port "${PORT}" "$@"
