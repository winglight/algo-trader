#!/usr/bin/env bash
set -euo pipefail

REDIS_HOST=${BACKTEST_REDIS_HOST:-${REDIS_HOST:-redis}}
REDIS_PORT=${BACKTEST_REDIS_PORT:-${REDIS_PORT:-6379}}
REDIS_PASSWORD=${BACKTEST_REDIS_PASSWORD:-${REDIS_PASSWORD:-}}
CHANNEL=${BACKTEST_SCENARIO_RESULT_CHANNEL:-backtest.results.baseline}

CLI_ARGS=(-h "$REDIS_HOST" -p "$REDIS_PORT")
if [[ -n "$REDIS_PASSWORD" ]]; then
  CLI_ARGS+=(-a "$REDIS_PASSWORD")
fi

redis-cli "${CLI_ARGS[@]}" PING >/dev/null

INIT_PASSWORD=${REDIS_PASSWORD:-backtest}

cat <<INIT | redis-cli "${CLI_ARGS[@]}"
MULTI
ACL SETUSER backtest-service on >${INIT_PASSWORD} ~* +@all
PUBLISH "$CHANNEL" "bootstrap"
EXEC
INIT
