#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/run/run_backtest_frontend.sh <command>

Commands:
  start        Install dependencies (if needed) and launch the Vite dev server in the background
  stop         Stop the dev server started via this script
  run          Run the dev server in the foreground (logs streamed to stdout)
  -h, --help   Show this help message

Environment overrides:
  PORT         Listen port for the Vite dev server (default: 5173)
  HOST         Bind host for the Vite dev server (default: 0.0.0.0)
  BACKTEST_FRONTEND_LOG_DIR  Directory for PID/log files (default: logs/backtest-frontend)
USAGE
}

ensure_npm() {
  if ! command -v npm >/dev/null 2>&1; then
    echo "npm is required but was not found on PATH" >&2
    exit 1
  fi
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
frontend_dir="${project_root}/front-backtest"
log_dir="${BACKTEST_FRONTEND_LOG_DIR:-${project_root}/logs/backtest-frontend}"
log_file="${log_dir}/dev.log"
pid_file="${log_dir}/vite-dev.pid"

run_install() {
  ensure_npm
  cd "$frontend_dir"
  if [ -d node_modules ]; then
    return
  fi

  if [ -f package-lock.json ]; then
    npm ci || npm install
  else
    npm install
  fi
}

start_dev_server() {
  local host="$1"
  local port="$2"
  shift 2

  mkdir -p "$log_dir"

  if [ -f "$pid_file" ]; then
    local existing_pid
    existing_pid="$(cat "$pid_file")"
    if [ -n "$existing_pid" ] && kill -0 "$existing_pid" >/dev/null 2>&1; then
      echo "[run-backtest-frontend] Dev server already running with PID $existing_pid (pid file: $pid_file)" >&2
      exit 1
    else
      rm -f "$pid_file"
    fi
  fi

  ensure_npm
  cd "$frontend_dir"
  run_install

  echo "[run-backtest-frontend] Starting Vite dev server on ${host}:${port} (logs: $log_file)"
  npm run dev -- --host "$host" --port "$port" "$@" >>"$log_file" 2>&1 &
  local pid=$!
  echo "$pid" >"$pid_file"
  echo "[run-backtest-frontend] Dev server started (PID: $pid)"
}

run_foreground_server() {
  local host="$1"
  local port="$2"
  shift 2

  ensure_npm
  cd "$frontend_dir"
  run_install

  echo "[run-backtest-frontend] Running Vite dev server on ${host}:${port} (foreground mode)"
  exec npm run dev -- --host "$host" --port "$port" "$@"
}

stop_dev_server() {
  if [ ! -f "$pid_file" ]; then
    echo "[run-backtest-frontend] No PID file found at $pid_file" >&2
    return 1
  fi

  local pid
  pid="$(cat "$pid_file")"
  if [ -z "$pid" ]; then
    echo "[run-backtest-frontend] PID file is empty: $pid_file" >&2
    rm -f "$pid_file"
    return 1
  fi

  if ! kill -0 "$pid" >/dev/null 2>&1; then
    echo "[run-backtest-frontend] Process $pid is not running, removing stale PID file" >&2
    rm -f "$pid_file"
    return 1
  fi

  echo "[run-backtest-frontend] Stopping dev server (PID: $pid)"
  kill "$pid" >/dev/null 2>&1 || true

  local waited=0
  local max_wait=10
  while kill -0 "$pid" >/dev/null 2>&1; do
    if [ "$waited" -ge "$max_wait" ]; then
      echo "[run-backtest-frontend] Process $pid did not exit after SIGTERM, sending SIGKILL"
      kill -KILL "$pid" >/dev/null 2>&1 || true
      break
    fi
    sleep 1
    waited=$((waited + 1))
  done

  rm -f "$pid_file"
  echo "[run-backtest-frontend] Dev server stopped"
}

command="${1:-}"; shift || true

case "$command" in
  start)
    host="${HOST:-0.0.0.0}"
    port="${PORT:-5173}"
    start_dev_server "$host" "$port" "$@"
    ;;
  stop)
    if ! stop_dev_server; then
      exit 1
    fi
    ;;
  run|foreground)
    host="${HOST:-0.0.0.0}"
    port="${PORT:-5173}"
    run_foreground_server "$host" "$port" "$@"
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    usage
    exit 1
    ;;
esac
