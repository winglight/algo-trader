#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/run/frontend.sh <command>

Commands:
  install        Install npm dependencies (uses npm ci when lockfile is present)
  dev            Run the Vite dev server on 0.0.0.0 (PORT env overrides default 5173)
  serve          Build, then serve the production bundle on 0.0.0.0 (PORT env overrides default 5173)
  build          Build the production bundle
  preview        Serve the production bundle for inspection (PREVIEW_PORT env overrides default 4173)
  lint           Run ESLint against the source tree
  check          Run lint and TypeScript project build sequentially

Any additional arguments after the command are forwarded to the underlying npm script.
USAGE
}

ensure_npm() {
  if ! command -v npm >/dev/null 2>&1; then
    echo "npm is required but was not found on PATH" >&2
    exit 1
  fi
}

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
frontend_dir="${project_root}/frontend"

load_runtime_feature_flags() {
  local env_file="${project_root}/.env"
  local configured_value=""
  if [ -f "$env_file" ]; then
    configured_value="$(sed -n 's/^VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=//p' "$env_file" | tail -n 1 | tr -d '\r' | xargs)"
  fi
  case "$configured_value" in
    true|false)
      export VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED="$configured_value"
      ;;
    "")
      ;;
    *)
      echo "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED must be true or false" >&2
      exit 1
      ;;
  esac
}

run_install() {
  ensure_npm
  if [ ! -f "${frontend_dir}/package.json" ]; then
    echo "frontend/package.json not found under ${frontend_dir}" >&2
    exit 1
  fi
  # The Docker setup keeps node_modules in a named volume.  Checking only a
  # couple of binaries lets that volume become stale when package.json gains a
  # dependency, so verify every declared top-level dependency before reusing it.
  if [ -x "${frontend_dir}/node_modules/.bin/vite" ] \
    && [ -x "${frontend_dir}/node_modules/.bin/tsc" ] \
    && npm --prefix "$frontend_dir" ls --depth=0 >/dev/null 2>&1; then
    return
  fi

  if [ -f "${frontend_dir}/package-lock.json" ]; then
    npm --prefix "$frontend_dir" ci || npm --prefix "$frontend_dir" install
  else
    npm --prefix "$frontend_dir" install
  fi
}

run_npm_script() {
  local script="$1"
  shift || true
  ensure_npm
  if [ ! -f "${frontend_dir}/package.json" ]; then
    echo "frontend/package.json not found under ${frontend_dir}" >&2
    exit 1
  fi
  run_install
  npm --prefix "$frontend_dir" run "$script" -- "$@"
}

command="${1:-}"
if [ -z "$command" ]; then
  usage
  exit 1
fi
shift || true

case "$command" in
  install)
    run_install
    ;;
  dev)
    port="${PORT:-5173}"
    load_runtime_feature_flags
    run_npm_script dev --host 0.0.0.0 --port "$port" --strictPort "$@"
    ;;
  serve)
    port="${PORT:-5173}"
    ensure_npm
    cd "$frontend_dir"
    run_install
    load_runtime_feature_flags
    npm run build
    npm run preview -- --host 0.0.0.0 --port "$port" --strictPort "$@"
    ;;
  build)
    load_runtime_feature_flags
    run_npm_script build "$@"
    ;;
  preview)
    port="${PREVIEW_PORT:-4173}"
    run_npm_script preview --host 0.0.0.0 --port "$port" --strictPort "$@"
    ;;
  lint)
    run_npm_script lint "$@"
    ;;
  check)
    ensure_npm
    cd "$frontend_dir"
    run_install
    load_runtime_feature_flags
    npm run lint -- "$@"
    npm run build
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "Unknown command: $command" >&2
    usage
    exit 1
    ;;
esac
