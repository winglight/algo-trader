#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SOURCE_DIR="${SOURCE_DIR:-${ROOT_DIR}/data/market-data}"
REMOTE_SSH_TARGET="${REMOTE_SSH_TARGET:-ubuntu@144.217.243.52}"
REMOTE_DIR="${REMOTE_DIR:-/home/ubuntu/algo-trader/data/market-data}"
SSH_PORT="${SSH_PORT:-22}"
SSH_STRICT_HOST_KEY_CHECKING="${SSH_STRICT_HOST_KEY_CHECKING:-accept-new}"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage:
  ./scripts/maintenance/sync_market_data_to_vps.sh [--dry-run]

Environment overrides:
  SOURCE_DIR                        Local source directory. Default: <repo>/data/market-data
  REMOTE_SSH_TARGET                 Remote SSH target. Default: ubuntu@144.217.243.52
  REMOTE_DIR                        Remote destination directory. Default: /home/ubuntu/algo-trader/data/market-data
  SSH_PORT                          SSH port. Default: 22
  SSH_STRICT_HOST_KEY_CHECKING      SSH strict host key checking mode. Default: accept-new

Notes:
  - Sync is one-way from local SOURCE_DIR to REMOTE_DIR.
  - The script updates and adds files on the remote side. It does not delete remote files.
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
  printf '[sync_market_data_to_vps] %s\n' "$*"
}

require_cmd ssh
require_cmd rsync

if [[ ! -d "${SOURCE_DIR}" ]]; then
  echo "Source directory does not exist: ${SOURCE_DIR}" >&2
  exit 1
fi

ssh_opts=(
  -p "${SSH_PORT}"
  -o BatchMode=yes
  -o StrictHostKeyChecking="${SSH_STRICT_HOST_KEY_CHECKING}"
)

rsync_opts=(
  -rltDz
  --omit-dir-times
  --chmod=Du=rwx,Dg=rwx,Do=rx,Fu=rw,Fg=rw,Fo=r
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

log "Ensuring remote destination exists: ${REMOTE_SSH_TARGET}:${REMOTE_DIR}"
ssh "${ssh_opts[@]}" "${REMOTE_SSH_TARGET}" "mkdir -p '${REMOTE_DIR}'"

log "Starting rsync from ${SOURCE_DIR} to ${REMOTE_SSH_TARGET}:${REMOTE_DIR}"
rsync "${rsync_opts[@]}" \
  -e "ssh -p ${SSH_PORT} -o BatchMode=yes -o StrictHostKeyChecking=${SSH_STRICT_HOST_KEY_CHECKING}" \
  "${SOURCE_DIR%/}/" \
  "${REMOTE_SSH_TARGET}:${REMOTE_DIR%/}/"

log "Sync completed"
