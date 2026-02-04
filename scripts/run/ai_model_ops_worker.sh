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

if [ -z "${AI_MODEL_OPS_CONFIG:-}" ] && [ -f "${project_root}/config/ai_model_ops.yml" ]; then
  export AI_MODEL_OPS_CONFIG="${project_root}/config/ai_model_ops.yml"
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

queues="$TRAIN_QUEUE,$OPTIMIZE_QUEUE"
if [ "$WORKER_MODE" = "train" ]; then
  queues="$TRAIN_QUEUE"
elif [ "$WORKER_MODE" = "optimize" ]; then
  queues="$OPTIMIZE_QUEUE"
fi

start_backend_ai_model_ops() {
  if "${project_root}/scripts/run/backend.sh" ai_model_ops status >/dev/null 2>&1; then
    return 0
  fi
  "${project_root}/scripts/run/backend.sh" restart ai_model_ops
}

start_frontend_model_ops() {
  if pgrep -f "frontend_model_ops.sh dev" >/dev/null 2>&1; then
    return 0
  fi
  mkdir -p "${project_root}/logs"
  nohup "${project_root}/scripts/run/frontend_model_ops.sh" dev > "${project_root}/logs/frontend_model_ops.log" 2>&1 &
}

start_mlflow() {
  if pgrep -f "mlflow ui" >/dev/null 2>&1; then
    return 0
  fi
  if ! command -v mlflow >/dev/null 2>&1; then
    echo "mlflow not found on PATH"
    return 0
  fi
  mkdir -p "${project_root}/logs"
  local mlflow_port="${MLFLOW_PORT:-5000}"
  local mlflow_backend="${MLFLOW_BACKEND_STORE_URI:-sqlite:///mlflow/mlflow.db}"
  local mlflow_artifacts="${MLFLOW_ARTIFACT_ROOT:-./mlflow/artifacts}"
  nohup mlflow ui --port "$mlflow_port" --backend-store-uri "$mlflow_backend" --default-artifact-root "$mlflow_artifacts" \
    > "${project_root}/logs/mlflow.log" 2>&1 &
}

if [ "$COMMAND" = "start" ] || [ "$COMMAND" = "restart" ]; then
  start_backend_ai_model_ops
  start_frontend_model_ops
  start_mlflow
fi

exec "$PYTHON_BIN" scripts/ai/ai_model_ops_worker.py \
  --queues "$queues" \
  --concurrency "$CONCURRENCY" \
  --loglevel "$LOGLEVEL"
