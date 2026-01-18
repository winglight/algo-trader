#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

usage() {
  cat <<'USAGE'
Usage: scripts/run/run_backtest_stack.sh <command>

Commands:
  start    Load backtest environment files and launch the backtest + strategy services
  stop     Stop the services started via this script
  status   Show whether the services are running
  -h, --help  Show this help message

Environment overrides:
  BACKTEST_STACK_PYTHON             Python interpreter to use (default: python)
  BACKTEST_STACK_SERVICE_ENV        Path to backtest service env file (default: config/backtest_service.env)
  BACKTEST_STACK_STRATEGY_ENV       Path to strategy service env file (default: config/backtest_strategy.env)
  BACKTEST_STACK_SERVICE_HOST       Bind host for the backtest service (default: 127.0.0.1)
  BACKTEST_STACK_SERVICE_PORT       Listen port for the backtest service (default: 8108)
  BACKTEST_STACK_STRATEGY_HOST      Bind host for the strategy service (default: 127.0.0.1)
  BACKTEST_STACK_STRATEGY_PORT      Listen port for the strategy service (default: 8104)
  BACKTEST_STACK_LOG_DIR            Directory for PID + log files (default: logs/backtest-stack)
USAGE
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
cd "$project_root"

PYTHON_BIN="${BACKTEST_STACK_PYTHON:-python}"
SERVICE_ENV_FILE="${BACKTEST_STACK_SERVICE_ENV:-${project_root}/config/backtest_service.env}"
STRATEGY_ENV_FILE="${BACKTEST_STACK_STRATEGY_ENV:-${project_root}/config/backtest_strategy.env}"
SERVICE_HOST="${BACKTEST_STACK_SERVICE_HOST:-${BACKTEST_SERVICE_HOST:-127.0.0.1}}"
SERVICE_PORT="${BACKTEST_STACK_SERVICE_PORT:-${BACKTEST_SERVICE_PORT:-8108}}"
STRATEGY_HOST="${BACKTEST_STACK_STRATEGY_HOST:-${STRATEGY_SERVICE_HOST:-127.0.0.1}}"
STRATEGY_PORT="${BACKTEST_STACK_STRATEGY_PORT:-${STRATEGY_SERVICE_PORT:-8104}}"
LOG_DIR="${BACKTEST_STACK_LOG_DIR:-${project_root}/logs/backtest-stack}"
SERVICE_LOG="${LOG_DIR}/backtest_service.log"
STRATEGY_LOG="${LOG_DIR}/strategy_service.log"
PID_FILE="${LOG_DIR}/backtest-stack.pids"

declare -a RECORDED_PIDS=()
declare -a RECORDED_NAMES=()
STOP_USED_PID_FILE=0

relative_to_root() {
  local path="$1"
  if [[ "$path" == "$project_root" ]]; then
    echo "."
  elif [[ "$path" == "$project_root/"* ]]; then
    echo "${path#$project_root/}"
  else
    echo "$path"
  fi
}

ensure_log_dir() {
  mkdir -p "$LOG_DIR"
}

load_env_file() {
  local env_file="$1"
  if [ ! -f "$env_file" ]; then
    echo "[run-backtest-stack] Missing environment file: $env_file" >&2
    exit 1
  fi
  echo "[run-backtest-stack] Loading $(relative_to_root "$env_file")"
  set -a
  # shellcheck disable=SC1090
  source "$env_file"
  set +a
}

parse_pid_file() {
  EXISTING_BACKTEST_PID=""
  EXISTING_STRATEGY_PID=""
  if [ ! -f "$PID_FILE" ]; then
    return 0
  fi
  while IFS=: read -r pid name; do
    if [ -z "$pid" ] || [ -z "$name" ]; then
      continue
    fi
    if kill -0 "$pid" >/dev/null 2>&1; then
      if [ "$name" = "backtest_service" ]; then
        EXISTING_BACKTEST_PID="$pid"
      elif [ "$name" = "strategy_service" ]; then
        EXISTING_STRATEGY_PID="$pid"
      fi
    fi
  done <"$PID_FILE"
}

write_pid_file() {
  : >"$PID_FILE"
  local i
  for ((i = 0; i < ${#RECORDED_PIDS[@]}; i++)); do
    printf '%s:%s\n' "${RECORDED_PIDS[$i]}" "${RECORDED_NAMES[$i]}" >>"$PID_FILE"
  done
}

start_service() {
  local name="$1"
  local module="$2"
  local host="$3"
  local port="$4"
  local log_file="$5"

  echo "[run-backtest-stack] Starting $name on ${host}:${port}"
  # Stream logs directly to the terminal for easier debugging; still run in background
  "$PYTHON_BIN" -m uvicorn "$module" --factory --host "$host" --port "$port" &
  local pid=$!
  RECORDED_PIDS+=("$pid")
  RECORDED_NAMES+=("$name")
  echo "[run-backtest-stack] $name started (PID: $pid, logs streamed to terminal)"
}

start_stack() {
  parse_pid_file
  if [ -n "${EXISTING_BACKTEST_PID:-}" ] || [ -n "${EXISTING_STRATEGY_PID:-}" ]; then
    echo "[run-backtest-stack] Services appear to be running already (PID file: $(relative_to_root "$PID_FILE"))" >&2
    echo "[run-backtest-stack] Use 'status' or 'stop' before starting again." >&2
    exit 1
  fi

  ensure_log_dir
  # Log files are still created but output is streamed to stdout for live debugging
  : >"$SERVICE_LOG"
  : >"$STRATEGY_LOG"

  load_env_file "$SERVICE_ENV_FILE"
  load_env_file "$STRATEGY_ENV_FILE"

  RECORDED_PIDS=()
  RECORDED_NAMES=()

  start_service "backtest_service" "src.backtest_service.application:create_app" "$SERVICE_HOST" "$SERVICE_PORT" "$SERVICE_LOG"
  start_service "strategy_service" "src.strategy_service.application:create_app" "$STRATEGY_HOST" "$STRATEGY_PORT" "$STRATEGY_LOG"

  write_pid_file

  # Keep foreground and handle Ctrl-C / SIGTERM to stop children cleanly
  stop_recorded_children() {
    local i pid name
    for ((i = 0; i < ${#RECORDED_PIDS[@]}; i++)); do
      pid="${RECORDED_PIDS[$i]}"
      name="${RECORDED_NAMES[$i]}"
      if kill -0 "$pid" >/dev/null 2>&1; then
        echo "[run-backtest-stack] Stopping $name (PID: $pid)"
        kill "$pid" >/dev/null 2>&1 || true
        wait_for_exit "$pid" "$name"
      fi
    done
    rm -f "$PID_FILE" || true
  }

  trap 'echo "[run-backtest-stack] Received interrupt, shutting down services"; stop_recorded_children' INT TERM
  echo "[run-backtest-stack] Stack running. Press Ctrl-C to stop."
  # Wait for both services; this keeps the script in the foreground
  local exit_status=0
  local i pid
  for ((i = 0; i < ${#RECORDED_PIDS[@]}; i++)); do
    pid="${RECORDED_PIDS[$i]}"
    if wait "$pid"; then
      :
    else
      exit_status=$?
    fi
  done
  trap - INT TERM
  echo "[run-backtest-stack] Services exited"
  exit "$exit_status"
}

wait_for_exit() {
  local pid="$1"
  local name="$2"
  local waited=0
  local max_wait=10
  while kill -0 "$pid" >/dev/null 2>&1; do
    if [ "$waited" -ge "$max_wait" ]; then
      echo "[run-backtest-stack] $name (PID: $pid) did not stop after SIGTERM, sending SIGKILL"
      kill -KILL "$pid" >/dev/null 2>&1 || true
      break
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

stop_pid_list() {
  STOP_USED_PID_FILE=0
  if [ -f "$PID_FILE" ]; then
    STOP_USED_PID_FILE=1
    while IFS=: read -r pid name; do
      if [ -z "$pid" ] || [ -z "$name" ]; then
        continue
      fi
      if kill -0 "$pid" >/dev/null 2>&1; then
        echo "[run-backtest-stack] Stopping $name (PID: $pid)"
        kill "$pid" >/dev/null 2>&1 || true
        wait_for_exit "$pid" "$name"
      fi
    done <"$PID_FILE"
    rm -f "$PID_FILE"
  fi
}

stop_by_pattern() {
  local pattern="$1"
  local name="$2"
  if pgrep -f "$pattern" >/dev/null 2>&1; then
    echo "[run-backtest-stack] Terminating lingering $name processes via pattern match"
    pkill -f "$pattern" || true
  fi
}

stop_stack() {
  STOP_USED_PID_FILE=0
  stop_pid_list
  local used_pid_file=$STOP_USED_PID_FILE

  if [ "$used_pid_file" -ne 0 ]; then
    # even if pid file was used, ensure no orphaned processes remain
    stop_by_pattern "uvicorn.*src.backtest_service.application:create_app" "backtest_service"
    stop_by_pattern "uvicorn.*src.strategy_service.application:create_app" "strategy_service"
  else
    echo "[run-backtest-stack] No PID file found, attempting to stop services via process name"
    stop_by_pattern "uvicorn.*src.backtest_service.application:create_app" "backtest_service"
    stop_by_pattern "uvicorn.*src.strategy_service.application:create_app" "strategy_service"
  fi

  stop_by_pattern "multiprocessing.spawn" "Python multiprocessing spawn helper"
  stop_by_pattern "multiprocessing.resource_tracker" "Python multiprocessing resource tracker"
}

status_stack() {
  parse_pid_file
  local found=0
  if [ -n "${EXISTING_BACKTEST_PID:-}" ]; then
    echo "[run-backtest-stack] backtest_service is running (PID: ${EXISTING_BACKTEST_PID})"
    found=1
  else
    echo "[run-backtest-stack] backtest_service is not running"
  fi
  if [ -n "${EXISTING_STRATEGY_PID:-}" ]; then
    echo "[run-backtest-stack] strategy_service is running (PID: ${EXISTING_STRATEGY_PID})"
    found=1
  else
    echo "[run-backtest-stack] strategy_service is not running"
  fi
  if [ "$found" -eq 0 ]; then
    # double-check via process list if pid file missing but process still running
    if pgrep -f "uvicorn.*src.backtest_service.application:create_app" >/dev/null 2>&1; then
      echo "[run-backtest-stack] Detected backtest_service uvicorn process without PID file"
    fi
    if pgrep -f "uvicorn.*src.strategy_service.application:create_app" >/dev/null 2>&1; then
      echo "[run-backtest-stack] Detected strategy_service uvicorn process without PID file"
    fi
  fi
}

if [ $# -eq 0 ]; then
  usage
  exit 1
fi

case "$1" in
  start)
    start_stack
    ;;
  stop)
    stop_stack
    ;;
  status)
    status_stack
    ;;
  -h|--help)
    usage
    ;;
  *)
    echo "Unknown command: $1" >&2
    usage
    exit 1
    ;;
esac
