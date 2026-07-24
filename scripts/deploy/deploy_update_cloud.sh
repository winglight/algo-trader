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

submodule_state() {
  # Keep only checkout state, commit and path. Exclude ref descriptions because
  # a fetch may rename those without changing any checked-out source code.
  git -C "$1" submodule status --recursive 2>/dev/null \
    | sed -E 's/^(.)([0-9a-f]+) ([^ ]+).*/\1\2 \3/'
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

  # Each repository is updated explicitly. Avoid an implicit recursive fetch:
  # it can fail on an unrelated root submodule before the root commit itself is
  # available, and it does not update the corresponding submodule worktree.
  run git -C "$path" fetch --no-recurse-submodules --prune origin "$branch"
  remote_ref="$(git -C "$path" rev-parse "origin/$branch")"
  if [[ "$before" != "$remote_ref" ]]; then
    run git -C "$path" merge --ff-only "$remote_ref"
  fi
  after="$(repo_head "$path")"
  log "$name head: ${before:0:12} -> ${after:0:12}"
  printf '%s\n' "$after"
}

update_root_submodules() {
  local frontend_path="$ROOT_DIR/frontend"
  local submodule_path
  local -a root_submodule_paths=()

  # cloud is updated as an independent repository by update_repo() below. A
  # plain recursive update here would check it out at the recorded gitlink and
  # detach HEAD, making the subsequent branch-only fast-forward fail.
  while IFS= read -r submodule_path; do
    [[ "$submodule_path" == "cloud" ]] && continue
    root_submodule_paths+=("$submodule_path")
  done < <(
    git -C "$ROOT_DIR" config -f .gitmodules --get-regexp '^submodule\..*\.path$' \
      | awk '{print $2}'
  )
  ((${#root_submodule_paths[@]} > 0)) || die "no non-cloud root submodules found"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "non-cloud root submodules would be synchronized to their recorded commits"
    return 0
  fi

  # Older frontend commits tracked this TypeScript incremental-build cache.
  # A local production build rewrites it and blocks checkout of the newer
  # commit where the file is deleted and ignored. Only discard this known
  # generated worktree change; staged or source changes must still stop Git.
  if git -C "$frontend_path" ls-files --error-unmatch tsconfig.tsbuildinfo >/dev/null 2>&1 \
    && ! git -C "$frontend_path" diff --quiet -- tsconfig.tsbuildinfo; then
    git -C "$frontend_path" diff --cached --quiet -- tsconfig.tsbuildinfo \
      || die "frontend/tsconfig.tsbuildinfo has staged changes; refusing to discard them"
    log "Restoring generated frontend/tsconfig.tsbuildinfo before submodule checkout"
    run git -C "$frontend_path" restore --worktree -- tsconfig.tsbuildinfo
  fi

  (
    cd "$ROOT_DIR"
    run git submodule sync --recursive
    run git submodule update --init --recursive -- "${root_submodule_paths[@]}"

    if git submodule status --recursive -- "${root_submodule_paths[@]}" | grep -Eq '^[-+U]'; then
      die "non-cloud root submodules do not match their recorded commits"
    fi
  )
}

update_cloud_submodules() {
  local cloud_path="$ROOT_DIR/cloud"
  local sdk_path="$cloud_path/packages/ati-shared-sdk"

  if [[ -d "$sdk_path/.git" || -f "$sdk_path/.git" ]]; then
    if [[ -n "$(git -C "$sdk_path" status --porcelain)" ]]; then
      die "cloud SDK submodule has uncommitted changes: $sdk_path"
    fi
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "cloud submodules would be synchronized to their recorded commits"
    return 0
  fi

  run git -C "$cloud_path" submodule sync --recursive
  run git -C "$cloud_path" submodule update --init --recursive

  if git -C "$cloud_path" submodule status --recursive | grep -Eq '^[-+U]'; then
    die "cloud submodules do not match their recorded commits"
  fi
}

verify_all_submodules() {
  if git -C "$ROOT_DIR" submodule status --recursive | grep -Eq '^[-+U]'; then
    die "submodules do not match their recorded commits after repository updates"
  fi
}

verify_production_frontend() {
  local name="$1" url="$2" html="" attempt

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "$name would be verified as a production bundle at $url"
    return 0
  fi

  for attempt in {1..15}; do
    if html="$(curl -fsS --max-time 5 "$url")"; then
      break
    fi
    sleep 2
  done
  [[ -n "$html" ]] || die "$name did not return HTML after deployment: $url"

  if grep -Eq '(/@vite/client|/@react-refresh|/src/[^"[:space:]]+\.(tsx?|jsx?))' <<<"$html"; then
    die "$name is serving a Vite development page instead of a production build: $url"
  fi
  if ! grep -Eq '/assets/[^"[:space:]]+\.(js|css)' <<<"$html"; then
    die "$name HTML does not reference a production asset bundle: $url"
  fi

  log "$name production bundle verified: $url"
}

verify_frontend_build_definitions() {
  local compose_file="$ROOT_DIR/cloud/docker/docker-compose.cloud-platform.yml"
  local frontend_dockerfile="$ROOT_DIR/cloud/docker/Dockerfile.frontend"
  local studio_dockerfile="$ROOT_DIR/cloud/docker/Dockerfile.frontend-studio"
  local base_dockerfile="$ROOT_DIR/cloud/docker/Dockerfile.frontend-build-base"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "frontend Compose services and production Dockerfiles would be verified"
    return 0
  fi

  grep -Fq 'dockerfile: docker/Dockerfile.frontend' "$compose_file" \
    || die "cloud-frontend is not configured to use Dockerfile.frontend"
  grep -Fq 'dockerfile: docker/Dockerfile.frontend-studio' "$compose_file" \
    || die "cloud-frontend-studio is not configured to use Dockerfile.frontend-studio"
  grep -Fq 'CLOUD_FRONTEND_BUILD_BASE_IMAGE' "$compose_file" \
    || die "cloud-frontend does not declare its dependency base image"
  grep -Fq 'CLOUD_FRONTEND_STUDIO_BUILD_BASE_IMAGE' "$compose_file" \
    || die "cloud-frontend-studio does not declare its dependency base image"
  [[ -f "$base_dockerfile" ]] \
    || die "Cloud frontend dependency base Dockerfile is missing"
  grep -Fq 'COPY docker/nginx.frontend.conf' "$frontend_dockerfile" \
    || die "Dockerfile.frontend does not contain the Nginx production stage"
  grep -Fq 'COPY docker/nginx.frontend-studio.conf' "$studio_dockerfile" \
    || die "Dockerfile.frontend-studio does not contain the Nginx production stage"
  grep -Fq 'proxy_pass http://cloud-gateway:8200' "$ROOT_DIR/cloud/docker/nginx.frontend.conf" \
    || die "Cloud frontend Nginx does not proxy API requests to Cloud Gateway"
  grep -Fq 'proxy_pass http://cloud-gateway:8200' "$ROOT_DIR/cloud/docker/nginx.frontend-studio.conf" \
    || die "Studio frontend Nginx does not proxy API requests to Cloud Gateway"
  if grep -Eq '(^|[[:space:]])npm[[:space:]]+(ci|install)([[:space:]]|$)' \
      "$frontend_dockerfile" "$studio_dockerfile"; then
    die "Frontend service Dockerfiles install dependencies; move them to Dockerfile.frontend-build-base"
  fi
}

verify_strategy_studio_image_definitions() {
  local compose_file="$ROOT_DIR/cloud/docker/docker-compose.cloud-platform.yml"
  local service_dockerfile="$ROOT_DIR/cloud/docker/Dockerfile.strategy-studio-service"
  local base_dockerfile="$ROOT_DIR/cloud/docker/Dockerfile.strategy-studio-base"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Strategy Studio dependency base and code-only service Dockerfile would be verified"
    return 0
  fi

  [[ -f "$base_dockerfile" ]] \
    || die "Strategy Studio base Dockerfile is missing"
  grep -Fq 'STRATEGY_STUDIO_BASE_IMAGE' "$compose_file" \
    || die "Strategy Studio Compose service does not declare STRATEGY_STUDIO_BASE_IMAGE"
  grep -Fq 'FROM ${STRATEGY_STUDIO_BASE_IMAGE}' "$service_dockerfile" \
    || die "Strategy Studio service does not use its dependency base image"
  if grep -Eq '(^|[[:space:]])(pip|apt(-get)?|playwright)[[:space:]]' "$service_dockerfile"; then
    die "Strategy Studio service Dockerfile installs dependencies; move them to Dockerfile.strategy-studio-base"
  fi
}

deploy_cloud() {
  local compose_file="$ROOT_DIR/cloud/docker/docker-compose.cloud-platform.yml"

  # Build both browser applications explicitly. Their runtime images must be
  # Nginx production stages; the post-deploy checks below reject Vite dev HTML.
  verify_frontend_build_definitions
  verify_strategy_studio_image_definitions
  run docker compose -f "$compose_file" build --pull \
    cloud-strategy-studio-service \
    cloud-frontend \
    cloud-frontend-studio
  run docker compose -f "$compose_file" up -d --build --force-recreate \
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
  verify_production_frontend "Cloud Platform frontend" "http://127.0.0.1:5273/"
  verify_production_frontend "Strategy Studio frontend" "http://127.0.0.1:5274/"
}

main() {
  local root_before cloud_before root_after cloud_after
  local submodules_before submodules_after changed=0
  root_before="$(repo_head "$ROOT_DIR")"
  cloud_before="$(repo_head "$ROOT_DIR/cloud")"
  submodules_before="$(submodule_state "$ROOT_DIR")"
  root_after="$(update_repo root "$ROOT_DIR" main | tail -n 1)"
  update_root_submodules
  cloud_after="$(update_repo cloud "$ROOT_DIR/cloud" main | tail -n 1)"
  update_cloud_submodules
  verify_all_submodules
  submodules_after="$(submodule_state "$ROOT_DIR")"

  if [[ "$root_before" != "$root_after" \
    || "$cloud_before" != "$cloud_after" \
    || "$submodules_before" != "$submodules_after" ]]; then
    changed=1
  fi
  if [[ "$FORCE_DEPLOY" -eq 1 || "$changed" -eq 1 ]]; then
    deploy_cloud
  else
    log "No cloud repository change; cloud containers were not redeployed."
  fi
  run docker ps --format "table {{.Names}}\t{{.Status}}"
  log "Cloud deployment finished. log=$LOG_FILE"
}

main "$@"
