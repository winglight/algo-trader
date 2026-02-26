#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/docker/docker-compose.backtest.yml"

usage() {
  cat <<'USAGE'
Usage: ./scripts/run/backend_backtest.sh <command>

Commands:
  up         Build and start backtest container group
  down       Stop and remove backtest container group
  restart    Restart backtest container group
  logs       Tail logs from backtest services
  ps         Show running backtest containers
  config     Validate compose config
USAGE
}

if [ $# -lt 1 ]; then
  usage
  exit 1
fi

cmd="$1"
shift || true

case "$cmd" in
  up)
    docker compose -f "$COMPOSE_FILE" up -d --build "$@"
    ;;
  down)
    docker compose -f "$COMPOSE_FILE" down "$@"
    ;;
  restart)
    docker compose -f "$COMPOSE_FILE" down "$@"
    docker compose -f "$COMPOSE_FILE" up -d --build "$@"
    ;;
  logs)
    docker compose -f "$COMPOSE_FILE" logs -f --tail=200 "$@"
    ;;
  ps)
    docker compose -f "$COMPOSE_FILE" ps "$@"
    ;;
  config)
    docker compose -f "$COMPOSE_FILE" config "$@"
    ;;
  *)
    usage
    exit 1
    ;;
esac
