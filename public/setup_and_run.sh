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

TWS_USERID="$(prompt_secret TWS_USERID "Please input TWS_USERID")"
TWS_PASSWORD="$(prompt_secret TWS_PASSWORD "Please input TWS_PASSWORD")"
VNC_SERVER_PASSWORD="$(prompt_secret VNC_SERVER_PASSWORD "Please input VNC_SERVER_PASSWORD")"
REDIS_PASSWORD="$(prompt_secret REDIS_PASSWORD "Please input REDIS_PASSWORD")"
MARIADB_PASSWORD="$(prompt_secret MARIADB_PASSWORD "Please input MARIADB_PASSWORD")"

# 4) update middle/.env
sed -i '' -e "s/^TWS_USERID=.*/TWS_USERID=${TWS_USERID}/" \
          -e "s/^TWS_PASSWORD=.*/TWS_PASSWORD=${TWS_PASSWORD}/" \
          -e "s/^VNC_SERVER_PASSWORD=.*/VNC_SERVER_PASSWORD=${VNC_SERVER_PASSWORD}/" \
          -e "s/^REDIS_PASSWORD=.*/REDIS_PASSWORD=${REDIS_PASSWORD}/" \
          -e "s/^MARIADB_PASSWORD=.*/MARIADB_PASSWORD=${MARIADB_PASSWORD}/" "${MIDDLE_DIR}/.env"

# 5) start infra
(
  cd "${MIDDLE_DIR}"
  docker compose up -d
)

# 6) init mariadb user/db and import SQL
wait_for_mariadb() {
  local tries=60
  while [ $tries -gt 0 ]; do
    if docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -c "mysqladmin ping -uroot -p\"${MARIADB_PASSWORD}\" --silent" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
    tries=$((tries-1))
  done
  return 1
}

wait_for_mariadb || { echo "MariaDB 未就绪" >&2; exit 1; }

docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -lc "mysql -uroot -p\"${MARIADB_PASSWORD}\" -e \"CREATE DATABASE IF NOT EXISTS algo_trader; CREATE USER IF NOT EXISTS 'algo_trader'@'%' IDENTIFIED BY '${MARIADB_PASSWORD}'; GRANT ALL PRIVILEGES ON algo_trader.* TO 'algo_trader'@'%'; FLUSH PRIVILEGES;\""

docker compose -f "${MIDDLE_DIR}/docker-compose.yml" exec -T mariadb sh -lc "mysql -uroot -p\"${MARIADB_PASSWORD}\" algo_trader" < "${ROOT_DIR}/mariadb_init.sql"

# 6) update public .env (REDIS_URL, MARIADB_URL)
update_env_line() {
  local file="$1" key="$2" value="$3"
  if grep -q "^${key}=" "$file"; then
    sed -i '' -e "s|^${key}=.*|${key}=${value}|" "$file"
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