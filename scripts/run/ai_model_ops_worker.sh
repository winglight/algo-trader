#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
cd "$project_root"

PYTHON_BIN="${AI_MODEL_OPS_WORKER_PYTHON:-python}"
WORKER_MODE="${1:-all}"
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

exec "$PYTHON_BIN" scripts/ai/ai_model_ops_worker.py \
  --queues "$queues" \
  --concurrency "$CONCURRENCY" \
  --loglevel "$LOGLEVEL"
