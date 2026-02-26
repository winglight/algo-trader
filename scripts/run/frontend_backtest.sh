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
LOG_FILE="${LOG_DIR}/frontend-backtest.log"
PORT="${PORT:-5188}"

start_server() {
  mkdir -p "${LOG_DIR}"
  if [ ! -d "${FRONTEND_DIR}" ]; then
    echo "Missing frontend-backtest directory: ${FRONTEND_DIR}" >&2
    exit 1
  fi
  if [ -f "${PID_FILE}" ] && kill -0 "$(cat "${PID_FILE}")" >/dev/null 2>&1; then
    echo "frontend-backtest already running (pid $(cat "${PID_FILE}"))"
    return
  fi
  (
    cd "${FRONTEND_DIR}"
    nohup python3 -m http.server "${PORT}" --bind 0.0.0.0 >>"${LOG_FILE}" 2>&1 &
    echo $! >"${PID_FILE}"
  )
  sleep 1
  if [ -f "${PID_FILE}" ] && kill -0 "$(cat "${PID_FILE}")" >/dev/null 2>&1; then
    echo "frontend-backtest started: http://127.0.0.1:${PORT}"
    return
  fi
  echo "frontend-backtest failed to start, see ${LOG_FILE}" >&2
  rm -f "${PID_FILE}"
  return 1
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
  echo "frontend-backtest stopped"
}

status_server() {
  if [ -f "${PID_FILE}" ] && kill -0 "$(cat "${PID_FILE}")" >/dev/null 2>&1; then
    echo "frontend-backtest running (pid $(cat "${PID_FILE}")) on port ${PORT}"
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
