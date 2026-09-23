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

cd /app
export PYTHONPATH="/app/packages/ati-shared-sdk/src:/app/packages/broker-sdk/src:/app:/app/src${PYTHONPATH:+:${PYTHONPATH}}"

if [[ -n "${REDIS_URL:-}" ]]; then
  REDIS_URL="${REDIS_URL//127.0.0.1/host.docker.internal}"
  REDIS_URL="${REDIS_URL//localhost/host.docker.internal}"
  export REDIS_URL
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

if [[ ! -f ".env" && -f ".env.example" ]]; then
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
  if [[ -f ".env" ]]; then
    load_env_file ".env"
  fi
  load_env_file "${ENV_PATH}"
  for name in "${!PRESERVED_ENV[@]}"; do
    export "${name}=${PRESERVED_ENV[$name]}"
  done
fi

# Compose resolves env_file entries before this script can rewrite the mounted
# files. Do not let a stale loopback value restored from that initial process
# environment undo the container-safe Strategy Spec registration host.
case "${STRATEGY_SPEC_SERVICE_REGISTRY_HOST:-}" in
  localhost|127.0.0.1|0.0.0.0)
    export STRATEGY_SPEC_SERVICE_REGISTRY_HOST="strategy-spec-service"
    ;;
esac

# Audit env files generated on the host correctly advertise loopback for a
# host-side process. Inside Compose the same mounted file must advertise the
# service DNS name or every registry consumer receives an unreachable address.
case "${AUDIT_SERVICE_REGISTRY_HOST:-}" in
  localhost|127.0.0.1|0.0.0.0)
    export AUDIT_SERVICE_REGISTRY_HOST="audit-service"
    ;;
esac

exec uvicorn "${UVICORN_APP}" --host 0.0.0.0 --port "${PORT}" "$@"
