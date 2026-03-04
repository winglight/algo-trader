#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/run/frontend_backtest.sh <command>

Commands:
  dev       Run static frontend server (default port 5188)
  stop      Stop static frontend server
  status    Show static frontend server status
USAGE
}

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FRONTEND_DIR="${ROOT_DIR}/frontend-backtest"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${LOG_DIR}/frontend-backtest.pid"
PORT_FILE="${LOG_DIR}/frontend-backtest.port"
PORT="${PORT:-5188}"

port_in_use() {
  local port="$1"
  if command -v lsof >/dev/null 2>&1; then
    if lsof -nP -tiTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
      return 0
    fi
    return 1
  fi
  python3 - "$port" <<'PY'
import socket
import sys

port = int(sys.argv[1])
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    sock.bind(("0.0.0.0", port))
except OSError:
    sys.exit(0)
finally:
    sock.close()
sys.exit(1)
PY
}

select_port() {
  local port="$1"
  while port_in_use "$port"; do
    port=$((port + 1))
  done
  printf '%s' "$port"
}

start_server() {
  mkdir -p "${LOG_DIR}"
  if [ ! -d "${FRONTEND_DIR}" ]; then
    echo "Missing frontend-backtest directory: ${FRONTEND_DIR}" >&2
    exit 1
  fi
  if [ -f "${PID_FILE}" ]; then
    if kill -0 "$(cat "${PID_FILE}")" >/dev/null 2>&1; then
      local running_port="${PORT}"
      if [ -f "${PORT_FILE}" ]; then
        running_port="$(cat "${PORT_FILE}")"
      fi
      echo "frontend-backtest already running (pid $(cat "${PID_FILE}")) on port ${running_port}, restarting"
      stop_server
    else
      rm -f "${PID_FILE}" "${PORT_FILE}"
    fi
  fi
  local selected_port
  selected_port="$(select_port "${PORT}")"
  if [ "${selected_port}" != "${PORT}" ]; then
    echo "Port ${PORT} is in use, switching to ${selected_port}"
  fi
  cd "${FRONTEND_DIR}"
  python3 -m http.server "${selected_port}" --bind 0.0.0.0 &
  local server_pid=$!
  echo "${server_pid}" >"${PID_FILE}"
  echo "${selected_port}" >"${PORT_FILE}"
  echo "frontend-backtest started: http://127.0.0.1:${selected_port}"
  trap 'kill "${server_pid}" >/dev/null 2>&1 || true; rm -f "${PID_FILE}" "${PORT_FILE}"' INT TERM EXIT
  wait "${server_pid}"
}

stop_server() {
  if [ ! -f "${PID_FILE}" ]; then
    echo "frontend-backtest is not running"
    return
  fi
  local pid
  pid="$(cat "${PID_FILE}")"
  if kill -0 "${pid}" >/dev/null 2>&1; then
    kill "${pid}" >/dev/null 2>&1 || true
  fi
  rm -f "${PID_FILE}"
  rm -f "${PORT_FILE}"
  echo "frontend-backtest stopped"
}

status_server() {
  if [ -f "${PID_FILE}" ] && kill -0 "$(cat "${PID_FILE}")" >/dev/null 2>&1; then
    local running_port="${PORT}"
    if [ -f "${PORT_FILE}" ]; then
      running_port="$(cat "${PORT_FILE}")"
    fi
    echo "frontend-backtest running (pid $(cat "${PID_FILE}")) on port ${running_port}"
  else
    echo "frontend-backtest not running"
  fi
}

command="${1:-}"
if [ -z "${command}" ]; then
  usage
  exit 1
fi

case "${command}" in
  dev)
    start_server
    ;;
  stop)
    stop_server
    ;;
  status)
    status_server
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "Unknown command: ${command}" >&2
    usage
    exit 1
    ;;
esac
