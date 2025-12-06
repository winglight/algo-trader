#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MIDDLE_DIR="${ROOT_DIR}/middle"

copy_if_missing() {
  local src="$1" dst="$2"
  if [ ! -f "$dst" ]; then
    cp "$src" "$dst"
  fi
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing required command: $1" >&2
    exit 1
  fi
}

require_cmd docker
require_cmd sed

# 1) middle/.env from example
copy_if_missing "${MIDDLE_DIR}/.env.example" "${MIDDLE_DIR}/.env"

# 2) public/.env from example
copy_if_missing "${ROOT_DIR}/.env.example" "${ROOT_DIR}/.env"

prompt_secret() {
  local var="$1" prompt="$2"
  local value
  read -r -p "$prompt: " value
  printf '%s' "$value"
}

# Read key value from an env file (after first '=')
read_env_value() {
  local file="$1" key="$2"
  if [ -f "$file" ]; then
    grep -E "^${key}=" "$file" | tail -n 1 | cut -d'=' -f2-
  fi
}

# Use current middle/.env value if set and not default, else prompt
get_or_prompt() {
  local key="$1" prompt="$2"
  local current default
  current="$(read_env_value "${MIDDLE_DIR}/.env" "$key")"
  default="$(read_env_value "${MIDDLE_DIR}/.env.example" "$key")"
  if [ -n "$current" ] && [ "$current" != "$default" ]; then
    printf '%s' "$current"
  else
    prompt_secret "$key" "$prompt"
  fi
}

TWS_USERID="$(get_or_prompt TWS_USERID "Please input TWS_USERID")"
TWS_PASSWORD="$(get_or_prompt TWS_PASSWORD "Please input TWS_PASSWORD")"
VNC_SERVER_PASSWORD="$(get_or_prompt VNC_SERVER_PASSWORD "Please input VNC_SERVER_PASSWORD")"
REDIS_PASSWORD="$(get_or_prompt REDIS_PASSWORD "Please input REDIS_PASSWORD")"
MARIADB_PASSWORD="$(get_or_prompt MARIADB_PASSWORD "Please input MARIADB_PASSWORD")"

# 4) update middle/.env (escape sed replacement to handle '&' and delimiter)
sed_escape_repl_pipe() {
  # Escape characters that have special meaning in sed replacement with '|' delimiter
  # Specifically: '&' (expands to match) and '|' (our delimiter)
  printf '%s' "$1" | sed -e 's/[|&]/\\&/g'
}

# Escape for double-quoted shell context inside container commands
# Escapes: \  $  " to avoid inner-shell expansion/capture
sh_escape_dq() {
  printf '%s' "$1" | sed -e 's/[\\$"]/\\&/g'
}

# Escape for SQL single-quoted string literal
# Escapes: backslash and single quote for MySQL default backslash-escape mode
mysql_escape_sq() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e "s/'/\\'/g"
}

SAFE_TWS_USERID="$(sed_escape_repl_pipe "$TWS_USERID")"
SAFE_TWS_PASSWORD="$(sed_escape_repl_pipe "$TWS_PASSWORD")"
SAFE_VNC_SERVER_PASSWORD="$(sed_escape_repl_pipe "$VNC_SERVER_PASSWORD")"
SAFE_REDIS_PASSWORD="$(sed_escape_repl_pipe "$REDIS_PASSWORD")"
SAFE_MARIADB_PASSWORD="$(sed_escape_repl_pipe "$MARIADB_PASSWORD")"

sed -i '' \
  -e "s|^TWS_USERID=.*|TWS_USERID=${SAFE_TWS_USERID}|" \
  -e "s|^TWS_PASSWORD=.*|TWS_PASSWORD=${SAFE_TWS_PASSWORD}|" \
  -e "s|^VNC_SERVER_PASSWORD=.*|VNC_SERVER_PASSWORD=${SAFE_VNC_SERVER_PASSWORD}|" \
  -e "s|^REDIS_PASSWORD=.*|REDIS_PASSWORD=${SAFE_REDIS_PASSWORD}|" \
  -e "s|^MARIADB_PASSWORD=.*|MARIADB_PASSWORD=${SAFE_MARIADB_PASSWORD}|" "${MIDDLE_DIR}/.env"

# 5) start infra
(
  cd "${MIDDLE_DIR}"
  docker compose up -d
)

# 6) init mariadb user/db and import SQL
wait_for_mariadb() {
  local tries=60
  while [ $tries -gt 0 ]; do
    local DQ_MARIADB_PASSWORD
    DQ_MARIADB_PASSWORD="$(sh_escape_dq "${MARIADB_PASSWORD}")"
    if docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -c "mysqladmin ping -uroot -p\"${DQ_MARIADB_PASSWORD}\" --silent" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
    tries=$((tries-1))
  done
  return 1
}

wait_for_mariadb || { echo "MariaDB 未就绪" >&2; exit 1; }

DQ_MARIADB_PASSWORD="$(sh_escape_dq "${MARIADB_PASSWORD}")"
SQL_MARIADB_PASSWORD="$(mysql_escape_sq "${MARIADB_PASSWORD}")"

docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -lc "mysql -uroot -p\"${DQ_MARIADB_PASSWORD}\" -e \"CREATE DATABASE IF NOT EXISTS algo_trader; CREATE USER IF NOT EXISTS 'algo_trader'@'%' IDENTIFIED BY '${SQL_MARIADB_PASSWORD}'; GRANT ALL PRIVILEGES ON algo_trader.* TO 'algo_trader'@'%'; FLUSH PRIVILEGES;\""

docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -lc "mysql -uroot -p\"${DQ_MARIADB_PASSWORD}\" algo_trader" < "${ROOT_DIR}/mariadb_init.sql"

# 6) update public .env (REDIS_URL, MARIADB_URL)
update_env_line() {
  local file="$1" key="$2" value="$3"
  local escaped_value
  escaped_value="$(printf '%s' "$value" | sed -e 's/[|&]/\\&/g')"
  if grep -q "^${key}=" "$file"; then
    sed -i '' -e "s|^${key}=.*|${key}=${escaped_value}|" "$file"
  else
    printf '\n%s=%s\n' "$key" "$value" >>"$file"
  fi
}

REDIS_URL="redis://:${REDIS_PASSWORD}@redis:6379/0"
MARIADB_URL="mariadb://algo_trader:${MARIADB_PASSWORD}@mariadb:3306/algo_trader"

update_env_line "${ROOT_DIR}/.env" REDIS_URL "$REDIS_URL"
update_env_line "${ROOT_DIR}/.env" MARIADB_URL "$MARIADB_URL"

# 7) run service stack
docker compose -f "${ROOT_DIR}/docker-compose.yml" up -d

echo "完成：中间件与服务容器已启动"
