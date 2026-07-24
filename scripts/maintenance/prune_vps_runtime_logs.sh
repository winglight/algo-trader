#!/usr/bin/env bash
set -euo pipefail

readonly LOG_ROOT="${ATI_RUNTIME_LOG_ROOT:-/home/ubuntu/ati-local-runtime/logs}"
readonly TODAY_UTC="$(date -u +%F)"
readonly LOCK_FILE="${ATI_RUNTIME_LOG_PRUNE_LOCK:-/run/lock/prune-ati-local-runtime-logs.lock}"

if [[ ! -d "$LOG_ROOT" ]]; then
  printf 'Log directory does not exist: %s\n' "$LOG_ROOT" >&2
  exit 1
fi

exec 9>"$LOCK_FILE"
flock -n 9 || exit 0

find_args=(
  "$LOG_ROOT"
  -regextype posix-extended
  -type f
  -regex '.*\.log\.[0-9]{4}-[0-9]{2}-[0-9]{2}$'
  '!'
  -name "*.log.${TODAY_UTC}"
)

case "${1:-}" in
  "")
    find "${find_args[@]}" -print -delete
    ;;
  --dry-run)
    find "${find_args[@]}" -print
    ;;
  *)
    printf 'Usage: %s [--dry-run]\n' "$0" >&2
    exit 2
    ;;
esac
