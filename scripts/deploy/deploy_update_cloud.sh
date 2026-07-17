#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

ROOT_DIR="${ROOT_DIR:-$HOME/algo-trader}"
LOG_DIR="${DEPLOY_LOG_DIR:-$HOME/deploy-logs}"
LOCK_FILE="${DEPLOY_LOCK_FILE:-$HOME/.deploy_update.lock}"
DRY_RUN=0
FORCE_DEPLOY=0
SKIP_GIT=0

export COMPOSE_IGNORE_ORPHANS=true

log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

usage() {
  cat <<'USAGE'
Usage: deploy_update_cloud.sh [--dry-run] [--force-deploy] [--skip-git]

Fast-forwards the root and cloud repositories on main, then redeploys only the
cloud platform and edge proxy. It never updates or restarts the public/local
trading installation; use the public installer's --update mode for that stack.

Options:
  --dry-run       Show planned git and Docker actions.
  --force-deploy  Redeploy cloud services even if no repository changed.
  --skip-git      Skip repository updates and only evaluate deployment.
USAGE
}

while (($# > 0)); do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --force-deploy) FORCE_DEPLOY=1 ;;
    --skip-git) SKIP_GIT=1 ;;
    --help|-h) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
  shift
done

mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/deploy-update-$(date -u +%Y%m%dT%H%M%SZ).log"
exec > >(tee -a "$LOG_FILE") 2>&1
exec 9>"$LOCK_FILE"
flock -n 9 || die "Another cloud deployment is already active."

run() {
  local rendered
  printf -v rendered '%q ' "$@"
  log "+ ${rendered% }"
  [[ "$DRY_RUN" -eq 1 ]] || "$@"
}

repo_head() {
  git -C "$1" rev-parse HEAD
}

update_repo() {
  local name="$1" path="$2" branch="$3"
  [[ -d "$path/.git" || -f "$path/.git" ]] || die "$name is not a git worktree: $path"

  local before current_branch remote_ref after
  before="$(repo_head "$path")"
  current_branch="$(git -C "$path" branch --show-current)"
  [[ "$current_branch" == "$branch" ]] || die "$name must be on $branch (current: ${current_branch:-detached})"

  # Root submodule worktrees are intentionally outside this cloud-only script's
  # scope. Protect every tracked/untracked root or cloud file from overwrite.
  if [[ -n "$(git -C "$path" status --porcelain --ignore-submodules=all)" ]]; then
    die "$name has uncommitted non-submodule changes: $path"
  fi

  if [[ "$SKIP_GIT" -eq 1 ]]; then
    printf '%s\n' "$before"
    return 0
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    remote_ref="$(git -C "$path" ls-remote origin "refs/heads/$branch" | awk 'NR == 1 {print $1}')"
    [[ -n "$remote_ref" ]] || die "Unable to resolve origin/$branch for $name"
    log "$name would fast-forward ${before:0:12} -> ${remote_ref:0:12}"
    printf '%s\n' "$remote_ref"
    return 0
  fi

  run git -C "$path" fetch --prune origin "$branch"
  remote_ref="$(git -C "$path" rev-parse "origin/$branch")"
  if [[ "$before" != "$remote_ref" ]]; then
    run git -C "$path" merge --ff-only "$remote_ref"
  fi
  after="$(repo_head "$path")"
  log "$name head: ${before:0:12} -> ${after:0:12}"
  printf '%s\n' "$after"
}

deploy_cloud() {
  run docker compose -f "$ROOT_DIR/cloud/docker/docker-compose.cloud-platform.yml" up -d --build --force-recreate \
    cloud-platform \
    cloud-studio-market-data \
    cloud-gateway \
    cloud-strategy-studio-service \
    cloud-agents-service \
    cloud-frontend \
    cloud-frontend-studio \
    cloud-official-site \
    cloud-service-watchdog
  run docker compose -f "$ROOT_DIR/cloud/docker/docker-compose.caddy.yml" up -d --force-recreate
}

main() {
  local root_before cloud_before root_after cloud_after changed=0
  root_before="$(repo_head "$ROOT_DIR")"
  cloud_before="$(repo_head "$ROOT_DIR/cloud")"
  root_after="$(update_repo root "$ROOT_DIR" main | tail -n 1)"
  cloud_after="$(update_repo cloud "$ROOT_DIR/cloud" main | tail -n 1)"

  [[ "$root_before" != "$root_after" || "$cloud_before" != "$cloud_after" ]] && changed=1
  if [[ "$FORCE_DEPLOY" -eq 1 || "$changed" -eq 1 ]]; then
    deploy_cloud
  else
    log "No cloud repository change; cloud containers were not redeployed."
  fi
  run docker ps --format "table {{.Names}}\t{{.Status}}"
  log "Cloud deployment finished. log=$LOG_FILE"
}

main "$@"
