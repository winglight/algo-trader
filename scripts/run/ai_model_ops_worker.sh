#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
cd "$project_root"

if [ -f "${project_root}/.env" ]; then
  set -a
  source "${project_root}/.env"
  set +a
fi
if [ -f "${project_root}/config/ai_model_ops_service.env" ]; then
  set -a
  source "${project_root}/config/ai_model_ops_service.env"
  set +a
fi

normalize_redis_host() {
  local url="$1"
  url="${url#redis://}"
  url="${url#rediss://}"
  url="${url#*:*@}"
  url="${url%%/*}"
  url="${url%%:*}"
  echo "$url"
}

if [ -n "${REDIS_URL:-}" ]; then
  broker_host="$(normalize_redis_host "${AI_MODEL_OPS_BROKER_URL:-}")"
  result_host="$(normalize_redis_host "${AI_MODEL_OPS_RESULT_BACKEND:-}")"
  if [ -z "${AI_MODEL_OPS_BROKER_URL:-}" ] || [ "$broker_host" = "redis" ] || [ "$broker_host" = "127.0.0.1" ] || [ "$broker_host" = "localhost" ]; then
    export AI_MODEL_OPS_BROKER_URL="${REDIS_URL}"
  fi
  if [ -z "${AI_MODEL_OPS_RESULT_BACKEND:-}" ] || [ "$result_host" = "redis" ] || [ "$result_host" = "127.0.0.1" ] || [ "$result_host" = "localhost" ]; then
    export AI_MODEL_OPS_RESULT_BACKEND="${REDIS_URL}"
  fi
fi

PYTHON_BIN="${AI_MODEL_OPS_WORKER_PYTHON:-python}"
COMMAND="${1:-start}"
WORKER_MODE="all"
if [ "$COMMAND" = "train" ] || [ "$COMMAND" = "optimize" ] || [ "$COMMAND" = "all" ]; then
  WORKER_MODE="$COMMAND"
  COMMAND="start"
fi
LOGLEVEL="${AI_MODEL_OPS_WORKER_LOGLEVEL:-info}"
CONCURRENCY="${AI_MODEL_OPS_WORKER_CONCURRENCY:-4}"
TRAIN_QUEUE="${AI_MODEL_OPS_TRAIN_QUEUE:-ai_model_ops.train}"
OPTIMIZE_QUEUE="${AI_MODEL_OPS_OPTIMIZE_QUEUE:-ai_model_ops.optimize}"
LOG_DATE="$(date +%Y-%m-%d)"
LOG_ROOT="${project_root}/logs"

backend_restart() {
  BACKEND_LOG_DATE_SUFFIX=1 BACKEND_TEE_LOGS=1 BACKEND_FORCE_LOG_REDIRECT=1 \
    "${project_root}/scripts/run/backend.sh" restart "$1"
}

kill_port_processes() {
  local port="$1"
  local pids=""
  if command -v lsof >/dev/null 2>&1; then
    pids="$(lsof -ti TCP:"${port}" -sTCP:LISTEN || true)"
  elif command -v ss >/dev/null 2>&1; then
    pids="$(ss -ltnp "sport = :${port}" 2>/dev/null | awk -F',' 'NR>1{print $2}' | awk -F'=' '{print $2}' | tr -d '"' | sort -u)"
  fi
  if [ -n "$pids" ]; then
    kill -9 $pids >/dev/null 2>&1 || true
  fi
}

queues="$TRAIN_QUEUE,$OPTIMIZE_QUEUE"
if [ "$WORKER_MODE" = "train" ]; then
  queues="$TRAIN_QUEUE"
elif [ "$WORKER_MODE" = "optimize" ]; then
  queues="$OPTIMIZE_QUEUE"
fi

stop_frontend_model_ops() {
  local pids=""
  pids="$(pgrep -f "frontend_model_ops.sh dev" || true)"
  if [ -z "$pids" ]; then
    return 0
  fi
  kill $pids >/dev/null 2>&1 || true
}

stop_mlflow() {
  local pids=""
  pids="$(pgrep -f "mlflow ui" || true)"
  if [ -z "$pids" ]; then
    local mlflow_port="${MLFLOW_PORT:-5000}"
    kill_port_processes "$mlflow_port"
    return 0
  fi
  kill $pids >/dev/null 2>&1 || true
  local mlflow_port="${MLFLOW_PORT:-5000}"
  kill_port_processes "$mlflow_port"
}

start_backend_ai_model_ops() {
  if "${project_root}/scripts/run/backend.sh" ai_model_ops status >/dev/null 2>&1; then
    return 0
  fi
  backend_restart ai_model_ops
}

start_backend_news() {
  if "${project_root}/scripts/run/backend.sh" news status >/dev/null 2>&1; then
    return 0
  fi
  backend_restart news
}

start_frontend_model_ops() {
  if pgrep -f "frontend_model_ops.sh dev" >/dev/null 2>&1; then
    return 0
  fi
  local log_dir="${LOG_ROOT}/frontend_model_ops"
  local log_file="${log_dir}/frontend_model_ops.log.${LOG_DATE}"
  mkdir -p "$log_dir"
  ("${project_root}/scripts/run/frontend_model_ops.sh" dev 2>&1 | tee -a "$log_file") &
}

start_mlflow() {
  local mlflow_port="${MLFLOW_PORT:-5000}"
  kill_port_processes "$mlflow_port"
  if pgrep -f "mlflow ui" >/dev/null 2>&1; then
    return 0
  fi
  if ! command -v mlflow >/dev/null 2>&1; then
    echo "mlflow not found on PATH"
    return 0
  fi
  local log_dir="${LOG_ROOT}/mlflow"
  local log_file="${log_dir}/mlflow.log.${LOG_DATE}"
  mkdir -p "$log_dir"
  local mlflow_backend="${MLFLOW_BACKEND_STORE_URI:-sqlite:///mlflow/mlflow.db}"
  local mlflow_artifacts="${MLFLOW_ARTIFACT_ROOT:-./mlflow/artifacts}"
  (mlflow ui --port "$mlflow_port" --backend-store-uri "$mlflow_backend" --default-artifact-root "$mlflow_artifacts" \
    2>&1 | tee -a "$log_file") &
}

if [ "$COMMAND" = "restart" ]; then
  stop_frontend_model_ops
  stop_mlflow
  backend_restart ai_model_ops
  backend_restart news
fi

if [ "$COMMAND" = "start" ] || [ "$COMMAND" = "restart" ]; then
  start_backend_ai_model_ops
  start_backend_news
  start_frontend_model_ops
  start_mlflow
fi

exec "$PYTHON_BIN" scripts/ai/ai_model_ops_worker.py \
  --queues "$queues" \
  --concurrency "$CONCURRENCY" \
  --loglevel "$LOGLEVEL"
