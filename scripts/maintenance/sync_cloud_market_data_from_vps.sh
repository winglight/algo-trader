#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORKSPACE_DIR="${WORKSPACE_DIR:-$(cd "${ROOT_DIR}/.." && pwd)}"
LOCAL_DIR="${LOCAL_DIR:-${WORKSPACE_DIR}/cloud/data/studio-market-data}"
REMOTE_SSH_TARGET="${REMOTE_SSH_TARGET:-ubuntu@144.217.243.52}"
REMOTE_DIR="${REMOTE_DIR:-/home/ubuntu/algo-trader-intelligence/cloud/data/studio-market-data}"
SSH_PORT="${SSH_PORT:-22}"
SSH_STRICT_HOST_KEY_CHECKING="${SSH_STRICT_HOST_KEY_CHECKING:-accept-new}"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage:
  ./scripts/maintenance/sync_cloud_market_data_from_vps.sh [--dry-run]

Environment overrides:
  LOCAL_DIR                         Local destination directory. Default: <workspace>/cloud/data/studio-market-data
  REMOTE_SSH_TARGET                 Remote SSH target. Default: ubuntu@144.217.243.52
  REMOTE_DIR                        Remote source directory. Default: /home/ubuntu/algo-trader-intelligence/cloud/data/studio-market-data
  SSH_PORT                          SSH port. Default: 22
  SSH_STRICT_HOST_KEY_CHECKING      SSH strict host key checking mode. Default: accept-new

Notes:
  - Sync is one-way from REMOTE_SSH_TARGET:REMOTE_DIR to LOCAL_DIR.
  - Repeated runs are incremental and idempotent: unchanged files are skipped.
  - The script updates and adds local files. It does not delete local-only files.
  - The script runs only when invoked; it does not install a scheduled job.
  - SSH key authentication must already be configured for the remote host.
EOF
}

while (($# > 0)); do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unsupported argument: $1" >&2
      usage
      exit 1
      ;;
  esac
  shift
done

require_cmd() {
  local cmd="$1"
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Missing required command: ${cmd}" >&2
    exit 1
  fi
}

log() {
  printf '[sync_cloud_market_data_from_vps] %s\n' "$*"
}

require_cmd ssh
require_cmd rsync

ssh_opts=(
  -p "${SSH_PORT}"
  -o BatchMode=yes
  -o StrictHostKeyChecking="${SSH_STRICT_HOST_KEY_CHECKING}"
)

rsync_opts=(
  -rltDz
  --omit-dir-times
  --human-readable
  --partial
  --exclude=.DS_Store
)

if [[ "${DRY_RUN}" -eq 1 ]]; then
  rsync_opts+=(
    --dry-run
    --itemize-changes
  )
fi

log "Checking remote source: ${REMOTE_SSH_TARGET}:${REMOTE_DIR}"
if ! ssh "${ssh_opts[@]}" "${REMOTE_SSH_TARGET}" "test -d '${REMOTE_DIR}'"; then
  echo "Remote source directory does not exist: ${REMOTE_SSH_TARGET}:${REMOTE_DIR}" >&2
  exit 1
fi

log "Ensuring local destination exists: ${LOCAL_DIR}"
mkdir -p "${LOCAL_DIR}"

log "Starting rsync from ${REMOTE_SSH_TARGET}:${REMOTE_DIR} to ${LOCAL_DIR}"
rsync "${rsync_opts[@]}" \
  -e "ssh -p ${SSH_PORT} -o BatchMode=yes -o StrictHostKeyChecking=${SSH_STRICT_HOST_KEY_CHECKING}" \
  "${REMOTE_SSH_TARGET}:${REMOTE_DIR%/}/" \
  "${LOCAL_DIR%/}/"

log "Sync completed"
