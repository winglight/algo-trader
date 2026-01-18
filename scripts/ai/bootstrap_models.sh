#!/usr/bin/env bash
set -euo pipefail

show_help() {
  cat <<'USAGE'
Usage: bootstrap_models.sh [--models MODEL[,MODEL...]] [--conda-env NAME] [--pip-extra-index-url URL]

Install model specific Python requirements defined under requirements/models/.
When --models is omitted the script installs dependencies for all available models.
USAGE
}

MODELS=()
CONDA_ENV=""
PIP_EXTRA_INDEX_URL=""
REPORT_PATH="config/env_check_report.json"
REQUIREMENTS_DIR="requirements/models"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --models)
      shift || { echo "Missing value for --models" >&2; exit 1; }
      processed=false
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --*)
            break
            ;;
        esac
        processed=true
        IFS=',' read -ra raw_models <<< "$1"
        for entry in "${raw_models[@]}"; do
          trimmed="${entry//[[:space:]]/}"
          if [[ -n "$trimmed" ]]; then
            MODELS+=("$trimmed")
          fi
        done
        shift || true
      done
      if [[ "$processed" == false ]]; then
        echo "Missing value for --models" >&2
        exit 1
      fi
      continue
      ;;
    --conda-env)
      shift || { echo "Missing value for --conda-env" >&2; exit 1; }
      CONDA_ENV="$1"
      ;;
    --pip-extra-index-url)
      shift || { echo "Missing value for --pip-extra-index-url" >&2; exit 1; }
      PIP_EXTRA_INDEX_URL="$1"
      ;;
    --report)
      shift || { echo "Missing value for --report" >&2; exit 1; }
      REPORT_PATH="$1"
      ;;
    --help|-h)
      show_help
      exit 0
      ;;
    --)
      shift
      break
      ;;
    *)
      echo "Unknown argument: $1" >&2
      show_help
      exit 1
      ;;
  esac
  shift || true
done

if [[ ! -d "$REQUIREMENTS_DIR" ]]; then
  echo "Missing requirements directory: $REQUIREMENTS_DIR" >&2
  exit 1
fi

if [[ ${#MODELS[@]} -eq 0 ]]; then
  for file in "$REQUIREMENTS_DIR"/*.txt; do
    [[ -e "$file" ]] || continue
    filename="$(basename "$file")"
    MODELS+=("${filename%.txt}")
  done
fi

if [[ ${#MODELS[@]} -eq 0 ]]; then
  echo "No model requirement files found in $REQUIREMENTS_DIR" >&2
  exit 1
fi

if [[ ${#MODELS[@]} -gt 0 ]]; then
  mapfile -t MODELS < <(printf '%s\n' "${MODELS[@]}" | awk 'NF' | sort -u)
fi

if [[ -n "$CONDA_ENV" ]]; then
  PYTHON_CMD=(conda run -n "$CONDA_ENV" python)
else
  PYTHON_CMD=(python)
fi

for model in "${MODELS[@]}"; do
  req_file="$REQUIREMENTS_DIR/${model}.txt"
  if [[ ! -f "$req_file" ]]; then
    echo "Skipping ${model}: missing requirement file $req_file" >&2
    continue
  fi
  echo "Installing requirements for ${model} (${req_file})"
  cmd=("${PYTHON_CMD[@]}" -m pip install)
  if [[ -n "$PIP_EXTRA_INDEX_URL" ]]; then
    cmd+=(--extra-index-url "$PIP_EXTRA_INDEX_URL")
  fi
  cmd+=(-r "$req_file")
  "${cmd[@]}"
  echo
done

if [[ -f "$REPORT_PATH" ]]; then
  echo "Reading environment check report from ${REPORT_PATH}"
  "${PYTHON_CMD[@]}" - <<'PY' "$REPORT_PATH"
import json
import sys
from pathlib import Path

report_path = Path(sys.argv[1])
try:
    data = json.loads(report_path.read_text(encoding="utf-8"))
except Exception as exc:  # pragma: no cover - runtime safeguard
    print(f"Failed to parse {report_path}: {exc}")
    sys.exit(0)

dependencies = data.get("dependencies", {})
missing = dependencies.get("missing_modules", [])
if missing:
    print("Missing Python modules detected:")
    for item in missing:
        module = item.get("module")
        models = item.get("models") or ["common"]
        suggestion = item.get("suggestion")
        print(f" - {module} (models: {', '.join(models)}) -> {suggestion}")
else:
    print("All declared Python modules are available.")

system = data.get("system", {})
gpu_info = system.get("gpus", {})
if isinstance(gpu_info, dict):
    count = gpu_info.get("count", 0)
    if not count:
        note = gpu_info.get("note") or "No GPU detected; models will fall back to CPU."
        print(note)
    errors = gpu_info.get("errors") or []
    for err in errors:
        print(f"GPU query error: {err}")

services = data.get("services", {}).get("services", {})
for name, payload in services.items():
    status = payload.get("status")
    if status != "ok":
        host = payload.get("host")
        port = payload.get("port")
        error = payload.get("error")
        print(f"Service {name} not reachable ({host}:{port}): {error}")
PY
else
  echo "No environment check report found at ${REPORT_PATH}."
fi
