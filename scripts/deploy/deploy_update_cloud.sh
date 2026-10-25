#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

WORKSPACE_DIR="${WORKSPACE_DIR:-$HOME/algo-trader-intelligence}"
ROOT_DIR="${ROOT_DIR:-$WORKSPACE_DIR/algo-trader}"
CLOUD_DIR="${CLOUD_DIR:-$WORKSPACE_DIR/cloud}"
SDK_DIR="${SDK_DIR:-$WORKSPACE_DIR/ati-shared-sdk}"
IB_DIR="${IB_DIR:-$WORKSPACE_DIR/algo-trader-ib}"
WEBSITE_DIR="${WEBSITE_DIR:-$WORKSPACE_DIR/winglight.github.io}"
WEBSITE_REPOSITORY_URL="${WEBSITE_REPOSITORY_URL:-git@github.com:winglight/winglight.github.io.git}"
WEBSITE_BRANCH="${WEBSITE_BRANCH:-V2}"
RUNTIME_LOG_PRUNE_CRON_FILE="${RUNTIME_LOG_PRUNE_CRON_FILE:-/etc/cron.d/ati-local-runtime-log-prune}"
LOG_DIR="${DEPLOY_LOG_DIR:-$HOME/deploy-logs}"
LOCK_FILE="${DEPLOY_LOCK_FILE:-$HOME/.deploy_update.lock}"
SDK_IMAGE_REVISION_FILE="${SDK_IMAGE_REVISION_FILE:-$HOME/.local/state/ati-cloud-deploy/shared-sdk-image-revision}"
STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE="${STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE:-$HOME/.local/state/ati-cloud-deploy/strategy-studio-image-fingerprint}"
declare -A FRONTEND_IMAGE_PENDING=()
FRONTEND_IMAGE_STATE_DIR="${FRONTEND_IMAGE_STATE_DIR:-$HOME/.local/state/ati-cloud-deploy/frontend-images}"
PRODUCT_SITES_REVISION_FILE="${PRODUCT_SITES_REVISION_FILE:-$HOME/.local/state/ati-cloud-deploy/product-sites-revisions}"
PRODUCT_SITE_NAMES=(broyustudio edge-under-test setup-atlas)
PRODUCT_FRONTEND_SERVICES=(cloud-broyustudio-site cloud-edge-site cloud-setup-site)
PRODUCT_SITES_ONLY=0
PRODUCT_SITES_CHANGED=0
PRODUCT_SERVICES_CHANGED=0
PRODUCT_SITES_REVISIONS=""
DRY_RUN=0
FORCE_DEPLOY=0
SKIP_GIT=0
KNOWN_PUBLIC_RELEASE_DRIFT=0
MARKET_DATA_STUDIO_ONLY=0
RUNTIME_SDK_ONLY=0
NARROW_STUDIO_FRONTEND=0
NARROW_RETAIN_SDK=0
NARROW_CLOUD_REVISION=""
NARROW_SDK_REVISION=""
NARROW_COMPOSE_OVERRIDE=""
OPTIONS_ONLY=0
ENABLE_OPTIONS_PEERS=0

export COMPOSE_IGNORE_ORPHANS=true

log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

usage() {
  cat <<'USAGE'
Usage: deploy_update_cloud.sh [--dry-run] [--force-deploy] [--skip-git]
       deploy_update_cloud.sh --product-sites [--dry-run] [--skip-git] [--force-deploy]

Fast-forwards the root, cloud, shared SDK and IB repositories on main and the
official website on V2, verifies their workspace layout, then redeploys the cloud
platform, official website and edge proxy when a deployment dependency changed.
Also updates BroYu Studio, Edge Under Test and SetupAtlas from their main branches.
Frontend-only changes rebuild only the three product website containers.
It never restarts the public/local trading
installation; use the public installer's --update mode for that stack.

Options:
  --dry-run       Show planned git and Docker actions.
  --force-deploy  Redeploy cloud services even if no repository changed.
  --skip-git      Skip repository updates and only evaluate deployment.
  --product-sites Update only BroYu/Edge/Setup and their Cloud adapters; no core restarts.
  --runtime-sdk-only        Update only SDK/Studio/data with idle worker and runtime identity gates.
  --studio-frontend         Include only the Studio frontend in --runtime-sdk-only.
  --retain-sdk              Keep the exact already-deployed SDK revision in --runtime-sdk-only.
  --market-data-studio-only  Update only data and Studio; no cron/prune/env regeneration.
  --cloud-revision SHA       Exact reviewed Cloud main revision for the narrow mode.
  --sdk-revision SHA         Exact reviewed SDK main revision for the narrow mode.
  --compose-override PATH    Public JSON override with accepted IB source readonly mounts.
  --options-only            Update/install only the independent VPS Options containers.
  --enable-options-peers    With --options-only, initialize Options auth and restart idle public peers using their existing images.
USAGE
}

while (($# > 0)); do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --force-deploy) FORCE_DEPLOY=1 ;;
    --skip-git) SKIP_GIT=1 ;;
    --product-sites) PRODUCT_SITES_ONLY=1 ;;
    --market-data-studio-only) MARKET_DATA_STUDIO_ONLY=1 ;;
    --runtime-sdk-only) RUNTIME_SDK_ONLY=1 ;;
    --studio-frontend) NARROW_STUDIO_FRONTEND=1 ;;
    --retain-sdk) NARROW_RETAIN_SDK=1 ;;
    --options-only) OPTIONS_ONLY=1 ;;
    --enable-options-peers) ENABLE_OPTIONS_PEERS=1 ;;
    --cloud-revision) [[ $# -gt 1 ]] || die "--cloud-revision needs a SHA"; NARROW_CLOUD_REVISION="$2"; shift ;;
    --sdk-revision) [[ $# -gt 1 ]] || die "--sdk-revision needs a SHA"; NARROW_SDK_REVISION="$2"; shift ;;
    --compose-override) [[ $# -gt 1 ]] || die "--compose-override needs a path"; NARROW_COMPOSE_OVERRIDE="$2"; shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
  shift
done

[[ "$ENABLE_OPTIONS_PEERS" -eq 0 || "$OPTIONS_ONLY" -eq 1 ]] || die "--enable-options-peers requires --options-only"
[[ "$OPTIONS_ONLY" -eq 0 || ( "$PRODUCT_SITES_ONLY" -eq 0 && "$MARKET_DATA_STUDIO_ONLY" -eq 0 && "$RUNTIME_SDK_ONLY" -eq 0 ) ]] || die "--options-only cannot be combined with another deployment mode"

[[ "$NARROW_STUDIO_FRONTEND" -eq 0 || "$RUNTIME_SDK_ONLY" -eq 1 ]] \
  || die "--studio-frontend requires --runtime-sdk-only"
[[ "$NARROW_RETAIN_SDK" -eq 0 || "$RUNTIME_SDK_ONLY" -eq 1 ]] \
  || die "--retain-sdk requires --runtime-sdk-only"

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
  local submodule_path
  local -a submodule_paths=()

  while IFS= read -r submodule_path; do
    case "$submodule_path" in
      cloud|public|packages/ati-shared-sdk) continue ;;
    esac
    submodule_paths+=("$submodule_path")
  done < <(
    git -C "$ROOT_DIR" config -f .gitmodules --get-regexp '^submodule\..*\.path$' \
      | awk '{print $2}'
  )
  ((${#submodule_paths[@]} > 0)) || return 0

  # Keep only checkout state, commit and path. Exclude ref descriptions because
  # a fetch may rename those without changing any checked-out source code.
  git -C "$ROOT_DIR" submodule status --recursive -- "${submodule_paths[@]}" 2>/dev/null \
    | sed -E 's/^(.)([0-9a-f]+) ([^ ]+).*/\1\2 \3/'
}

ensure_repo_link() {
  local name="$1" link_path="$2" target_path="$3" relative_target="$4"
  [[ -d "$target_path/.git" || -f "$target_path/.git" ]] \
    || die "$name target is not a git worktree: $target_path"

  if [[ -L "$link_path" ]]; then
    [[ "$(realpath "$link_path")" == "$(realpath "$target_path")" ]] \
      || die "$name link points to the wrong target: $link_path -> $(readlink "$link_path")"
    return 0
  fi
  [[ ! -e "$link_path" ]] || die "$name link path exists and is not a symlink: $link_path"
  run ln -s "$relative_target" "$link_path"
}

ensure_external_repo_links() {
  ensure_repo_link "root shared SDK" "$ROOT_DIR/packages/ati-shared-sdk" "$SDK_DIR" "../../ati-shared-sdk"
  ensure_repo_link "cloud shared SDK" "$CLOUD_DIR/packages/ati-shared-sdk" "$SDK_DIR" "../../ati-shared-sdk"
  ensure_repo_link "public IB repository" "$ROOT_DIR/public" "$IB_DIR" "../algo-trader-ib"
}

ensure_website_repo() {
  if [[ -d "$WEBSITE_DIR/.git" || -f "$WEBSITE_DIR/.git" ]]; then
    return 0
  fi
  [[ ! -e "$WEBSITE_DIR" ]] || die "website path exists and is not a git worktree: $WEBSITE_DIR"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "official website would be cloned from $WEBSITE_REPOSITORY_URL on $WEBSITE_BRANCH"
    return 0
  fi
  run git clone --branch "$WEBSITE_BRANCH" --single-branch \
    "$WEBSITE_REPOSITORY_URL" "$WEBSITE_DIR"
}

remote_branch_head() {
  local repository_url="$1" branch="$2"
  git ls-remote "$repository_url" "refs/heads/$branch" | awk 'NR == 1 {print $1}'
}

refresh_deploy_entrypoint() {
  local source="$ROOT_DIR/scripts/deploy/deploy_update_cloud.sh"
  local target="${DEPLOY_ENTRYPOINT:-$HOME/deploy_update.sh}"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "deployment entrypoint would be refreshed at $target"
    return 0
  fi
  if [[ ! -f "$target" ]] || ! cmp -s "$source" "$target"; then
    run install -m 0755 "$source" "$target"
  fi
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
  # The public installer owns generated service env files under config/;
  # tolerate them while pulling the .gitignore fix that makes them invisible
  # to future checks. Files below subdirectories remain protected.
  local dirty_status
  dirty_status="$(git -C "$path" status --porcelain --ignore-submodules=all --untracked-files=all)"
  if [[ "$name" == "public-ib" ]]; then
    dirty_status="$(printf '%s\n' "$dirty_status" | sed \
      -e '/^?? config\/[^/][^/]*\.env$/d' \
      -e '/^?? config\/[^/][^/]*\.env\.candidate\.[^/]*$/d')"
    if [[ "$KNOWN_PUBLIC_RELEASE_DRIFT" -eq 1 ]]; then
      dirty_status="$(printf '%s\n' "$dirty_status" | sed \
        -e '/^ M \.env\.example$/d')"
    fi
  fi
  if [[ -n "$dirty_status" ]]; then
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

# Product source locks describe the initial release. Routine updates follow the
# frontend repositories' main branches without editing Cloud's tracked lock.
update_product_sites() {
  [[ -f "$CLOUD_DIR/docker/docker-compose.product-sites.yml" ]] \
    || die "Cloud main does not contain the product website deployment configuration"
  exec 8>"${PRODUCT_DEPLOY_LOCK:-/tmp/ati-product-sites.lock}"
  flock -n 8 || die "Another product-site deployment is active"

  local name path branch before revision local_main recorded_cloud
  local cloud_revision="${1:-$(repo_head "$CLOUD_DIR")}"
  PRODUCT_SITES_REVISIONS="cloud $cloud_revision"
  for name in "${PRODUCT_SITE_NAMES[@]}"; do
    path="$WORKSPACE_DIR/$name"
    if [[ ! -e "$path" ]]; then
      [[ "$SKIP_GIT" -eq 0 ]] || die "$name is missing; cannot use --skip-git"
      if [[ "$DRY_RUN" -eq 1 ]]; then
        revision="$(remote_branch_head "git@github.com:winglight/$name.git" main)"
        [[ -n "$revision" ]] || die "Unable to resolve main for $name"
        log "$name would be cloned on main at ${revision:0:12}"
        PRODUCT_SITES_REVISIONS+=$'\n'"$name $revision"
        continue
      fi
      run git clone --branch main --single-branch "git@github.com:winglight/$name.git" "$path"
    fi
    [[ -d "$path/.git" || -f "$path/.git" ]] || die "$name is not a Git checkout: $path"
    [[ -z "$(git -C "$path" status --porcelain --untracked-files=all)" ]] \
      || die "Refusing to overwrite dirty $name checkout"
    branch="$(git -C "$path" branch --show-current)"
    [[ -z "$branch" || "$branch" == main ]] || die "$name must be on main or its detached release revision"
    before="$(repo_head "$path")"
    revision="$before"
    if [[ "$SKIP_GIT" -eq 0 ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        revision="$(git -C "$path" ls-remote origin refs/heads/main | awk 'NR == 1 {print $1}')"
        [[ -n "$revision" ]] || die "Unable to resolve origin/main for $name"
        log "$name would fast-forward ${before:0:12} -> ${revision:0:12} on main"
      else
        run git -C "$path" fetch --no-recurse-submodules --prune origin main
        revision="$(git -C "$path" rev-parse origin/main)"
        git -C "$path" merge-base --is-ancestor "$before" "$revision" \
          || die "$name contains commits outside origin/main; refusing to replace them"
        if [[ -z "$branch" ]]; then
          if local_main="$(git -C "$path" rev-parse --verify refs/heads/main 2>/dev/null)"; then
            git -C "$path" merge-base --is-ancestor "$local_main" "$revision" \
              || die "$name local main contains unpublished commits"
            run git -C "$path" checkout main
          else
            run git -C "$path" checkout -b main --track origin/main
          fi
        fi
        run git -C "$path" merge --ff-only origin/main
      fi
    fi
    log "$name release: ${before:0:12} -> ${revision:0:12}"
    PRODUCT_SITES_REVISIONS+=$'\n'"$name $revision"
  done
  # Record successful releases, rather than checkout changes: a failed build or
  # health check must be retried even though Git already advanced on that run.
  if [[ ! -f "$PRODUCT_SITES_REVISION_FILE" ]] \
    || [[ "$(cat "$PRODUCT_SITES_REVISION_FILE")" != "$PRODUCT_SITES_REVISIONS" ]]; then
    PRODUCT_SITES_CHANGED=1
  fi
  recorded_cloud="$(sed -n 's/^cloud //p' "$PRODUCT_SITES_REVISION_FILE" 2>/dev/null || true)"
  [[ "$recorded_cloud" == "$cloud_revision" ]] || PRODUCT_SERVICES_CHANGED=1
}

deploy_product_sites() {
  local -a compose=(docker compose -p ati-product-sites -f "$CLOUD_DIR/docker/docker-compose.product-sites.yml")
  local -a caddy=(docker compose -p docker -f "$CLOUD_DIR/docker/docker-compose.caddy.yml")
  local service port attempt healthy
  # Cloud owns all business code, Dockerfiles and routing; this entrypoint only
  # orchestrates those definitions against the updated sibling repositories.
  if [[ "$PRODUCT_SERVICES_CHANGED" -eq 1 || ! -f "$CLOUD_DIR/config/product_sites_gateway.env" ]]; then
    run install -m 0600 "$CLOUD_DIR/config/cloud_gateway_service.env" "$CLOUD_DIR/config/product_sites_gateway.env"
  fi
  run "${compose[@]}" config --quiet
  run "${compose[@]}" build "${PRODUCT_FRONTEND_SERVICES[@]}"
  if [[ "$PRODUCT_SERVICES_CHANGED" -eq 1 || "$FORCE_DEPLOY" -eq 1 ]]; then
    # Backend sources are bind-mounted: recreate adapters when Cloud changes.
    run "${compose[@]}" up -d --force-recreate \
      cloud-edge-under-test cloud-setup-atlas cloud-product-gateway "${PRODUCT_FRONTEND_SERVICES[@]}"
  else
    run "${compose[@]}" up -d --no-deps "${PRODUCT_FRONTEND_SERVICES[@]}"
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Would verify three website responses and product adapter health before recording this release"
  else
    for service in cloud-edge-under-test cloud-setup-atlas cloud-product-gateway; do
      case "$service" in
        cloud-edge-under-test) port=8118 ;;
        cloud-setup-atlas) port=8119 ;;
        *) port=8120 ;;
      esac
      healthy=0
      for attempt in {1..30}; do
        if docker exec "$service" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/healthz', timeout=3).read()" >/dev/null 2>&1; then
          healthy=1; break
        fi
        sleep 2
      done
      [[ "$healthy" -eq 1 ]] || { docker logs --tail 40 "$service"; die "$service failed its health check"; }
    done
    for service in "${PRODUCT_FRONTEND_SERVICES[@]}"; do
      run docker exec "$service" nginx -t
      run docker exec "$service" wget -q -O /dev/null http://127.0.0.1/
    done
  fi
  if [[ "$PRODUCT_SERVICES_CHANGED" -eq 1 || "$FORCE_DEPLOY" -eq 1 ]]; then
    run "${caddy[@]}" run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    run "${caddy[@]}" up -d --force-recreate caddy
  fi
  if [[ "$DRY_RUN" -eq 0 ]]; then
    mkdir -p "$(dirname "$PRODUCT_SITES_REVISION_FILE")"
    printf '%s\n' "$PRODUCT_SITES_REVISIONS" >"$PRODUCT_SITES_REVISION_FILE.tmp"
    mv "$PRODUCT_SITES_REVISION_FILE.tmp" "$PRODUCT_SITES_REVISION_FILE"
  fi
  log "BroYu Studio, Edge Under Test and SetupAtlas deployment finished"
}

update_product_sites_only() {
  local cloud_revision
  cloud_revision="$(update_repo cloud "$CLOUD_DIR" main | tail -n 1)"
  update_product_sites "$cloud_revision"
  # Explicit scoped runs rebuild even when the last deployed revisions match.
  deploy_product_sites
  log "Product-only update finished. log=$LOG_FILE"
}

repair_known_public_release_drift() {
  local status generated_sha256
  status="$(git -C "$IB_DIR" status --porcelain --ignore-submodules=all -- .env.example)"
  [[ "$status" == " M .env.example" ]] || return 0

  # Before 2026-08-15, the scheduled public image build ran
  # update_public_files.sh against ROOT_DIR/public. On the VPS that path is a
  # link to the independent public repository, so the build deterministically
  # overwrote this tracked example file. Repair only that exact known artifact;
  # every other local modification remains protected by update_repo().
  generated_sha256="$(sha256sum "$IB_DIR/.env.example" | awk '{print $1}')"
  [[ "$generated_sha256" == "e9fa8b51a260e8f930427bd4bf758df210edda2389ae2d3b1c10913fc11d51b1" ]] || return 0

  if [[ "$DRY_RUN" -eq 1 ]]; then
    KNOWN_PUBLIC_RELEASE_DRIFT=1
    log "known public release .env.example drift would be restored"
    return 0
  fi
  log "restoring known public release .env.example drift"
  run git -C "$IB_DIR" restore --worktree -- .env.example
}

update_root_submodules() {
  local frontend_path="$ROOT_DIR/frontend"
  local submodule_path
  local -a root_submodule_paths=()

  # Cloud, public and the SDK are independent repositories. Older root commits
  # may still list them in .gitmodules, so never hand those paths to submodule
  # update, which would replace links with detached checkouts.
  while IFS= read -r submodule_path; do
    case "$submodule_path" in
      cloud|public|packages/ati-shared-sdk) continue ;;
    esac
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

verify_all_submodules() {
  if submodule_state | grep -Eq '^[-+U]'; then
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

verify_waffo_payment_adapter() {
  local attempt

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Waffo payment adapter product mappings would be verified"
    return 0
  fi

  for attempt in {1..15}; do
    if docker exec cloud-waffo-payment node -e '
      const requiredPlans = ["research", "pro"];
      const requiredCredits = ["credits_500", "credits_1000", "credits_3000", "credits_6000"];
      fetch("http://127.0.0.1:8117/internal/readiness", {
        headers: {"x-cloud-service-secret": process.env.CLOUD_SERVICE_SHARED_SECRET ?? ""},
      }).then(async (response) => {
        const payload = await response.json();
        const mappings = payload.productMappings ?? {};
        const plans = mappings.plans ?? {};
        const creditPackages = mappings.creditPackages ?? {};
        const ready = response.ok
          && payload.checkoutConfigured === true
          && payload.webhookConfigured === true
          && payload.catalogConfigured === true
          && requiredPlans.every((code) => typeof plans[code] === "string" && plans[code].length > 0)
          && requiredCredits.every((code) => typeof creditPackages[code] === "string" && creditPackages[code].length > 0);
        process.exit(ready ? 0 : 1);
      }).catch(() => process.exit(1));
    '; then
      log "Waffo payment adapter checkout, webhook and product mappings verified"
      return 0
    fi
    sleep 2
  done

  die "Waffo payment adapter did not expose complete checkout product mappings after deployment"
}

verify_strategy_studio_service() {
  local attempt

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Strategy Studio backend health and runtime contract would be verified"
    return 0
  fi

  for attempt in {1..30}; do
    if docker exec cloud-strategy-studio-service python -c '
import json
from urllib.request import urlopen

with urlopen("http://127.0.0.1:8112/healthz", timeout=5) as response:
    payload = json.load(response)
    ready = (
        response.status == 200
        and payload.get("status") == "ok"
        and bool(payload.get("workflowContractVersion"))
        and bool(payload.get("workerRuntimeVersion"))
    )
raise SystemExit(0 if ready else 1)
'; then
      log "Strategy Studio backend health and runtime contract verified"
      return 0
    fi
    sleep 2
  done

  log "Strategy Studio backend failed its post-deployment health gate; recent container logs follow"
  docker logs --tail 100 cloud-strategy-studio-service >&2 || true
  die "Strategy Studio backend did not become healthy after deployment"
}

verify_frontend_build_definitions() {
  local compose_file="$CLOUD_DIR/docker/docker-compose.cloud-platform.yml"
  local frontend_dockerfile="$CLOUD_DIR/docker/Dockerfile.frontend"
  local studio_dockerfile="$CLOUD_DIR/docker/Dockerfile.frontend-studio"
  local base_dockerfile="$CLOUD_DIR/docker/Dockerfile.frontend-build-base"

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
  grep -Fq 'ati_shared_sdk: ../../ati-shared-sdk' "$compose_file" \
    || die "Cloud Compose does not declare the external shared SDK build context"
  grep -Fq 'algo_trader_tools: ../../algo-trader/tools' "$compose_file" \
    || die "Cloud watchdog does not declare the root tools build context"
  [[ -f "$base_dockerfile" ]] \
    || die "Cloud frontend dependency base Dockerfile is missing"
  grep -Fq 'COPY docker/nginx.frontend.conf' "$frontend_dockerfile" \
    || die "Dockerfile.frontend does not contain the Nginx production stage"
  grep -Fq 'COPY docker/nginx.frontend-studio.conf' "$studio_dockerfile" \
    || die "Dockerfile.frontend-studio does not contain the Nginx production stage"
  grep -Fq 'proxy_pass http://cloud-gateway:8200' "$CLOUD_DIR/docker/nginx.frontend.conf" \
    || die "Cloud frontend Nginx does not proxy API requests to Cloud Gateway"
  grep -Fq 'proxy_pass http://cloud-gateway:8200' "$CLOUD_DIR/docker/nginx.frontend-studio.conf" \
    || die "Studio frontend Nginx does not proxy API requests to Cloud Gateway"
  if grep -Eq '(^|[[:space:]])npm[[:space:]]+(ci|install)([[:space:]]|$)' \
      "$frontend_dockerfile" "$studio_dockerfile"; then
    die "Frontend service Dockerfiles install dependencies; move them to Dockerfile.frontend-build-base"
  fi
}

verify_strategy_studio_image_definitions() {
  local compose_file="$CLOUD_DIR/docker/docker-compose.cloud-platform.yml"
  local service_dockerfile="$CLOUD_DIR/docker/Dockerfile.strategy-studio-service"
  local base_dockerfile="$CLOUD_DIR/docker/Dockerfile.strategy-studio-base"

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
  grep -Fq 'COPY --from=ati_shared_sdk' "$service_dockerfile" \
    || die "Strategy Studio service does not copy the external shared SDK context"
  grep -Fq 'COPY --from=ati_shared_sdk' "$base_dockerfile" \
    || die "Strategy Studio base does not read the external shared SDK context"
  if grep -Eq '(^|[[:space:]])(pip|apt(-get)?|playwright)[[:space:]]' "$service_dockerfile"; then
    die "Strategy Studio service Dockerfile installs dependencies; move them to Dockerfile.strategy-studio-base"
  fi
}

frontend_dependency_fingerprint() {
  local target="$1" frontend_dir image relative_path file_digest
  case "$target" in
    cloud-frontend)
      frontend_dir=frontend
      image="${CLOUD_FRONTEND_BUILD_BASE_IMAGE:-ghcr.io/winglight/algo-trader/ati-cloud-frontend-build-base:latest}" ;;
    cloud-frontend-studio)
      frontend_dir=frontend-studio
      image="${CLOUD_FRONTEND_STUDIO_BUILD_BASE_IMAGE:-ghcr.io/winglight/algo-trader/ati-cloud-frontend-studio-build-base:latest}" ;;
    *) die "Unknown frontend dependency target: $target" ;;
  esac
  {
    printf 'target=%s\nimage=%s\nnode=%s\nplatforms=%s\n' "$target" "$image" "${NODE_BASE_IMAGE:-node:20-slim}" "$(native_build_platform)"
    for relative_path in "$frontend_dir/package.json" "$frontend_dir/package-lock.json" \
        docker/Dockerfile.frontend-build-base scripts/build_frontend_bases.sh scripts/native_build_platform.sh; do
      [[ -f "$CLOUD_DIR/$relative_path" ]] || die "Frontend dependency input is missing: $relative_path"
      file_digest="$(sha256sum "$CLOUD_DIR/$relative_path" | awk '{print $1}')"
      printf '%s=%s\n' "$relative_path" "$file_digest"
    done
  } | sha256sum | awk '{print $1}'
}

frontend_dependency_images_changed() {
  local target current previous
  for target in cloud-frontend cloud-frontend-studio; do
    current="$(frontend_dependency_fingerprint "$target")" || die "Unable to fingerprint $target dependencies"
    previous=""
    [[ ! -f "$FRONTEND_IMAGE_STATE_DIR/$target" ]] || previous="$(cat "$FRONTEND_IMAGE_STATE_DIR/$target")"
    if [[ "$current" != "$previous" ]]; then
      return 0
    fi
  done
  return 1
}

refresh_frontend_dependency_images() {
  local target current previous
  for target in cloud-frontend cloud-frontend-studio; do
    current="$(frontend_dependency_fingerprint "$target")" || die "Unable to fingerprint $target dependencies"
    FRONTEND_IMAGE_PENDING["$target"]="$current"
    previous=""
    [[ ! -f "$FRONTEND_IMAGE_STATE_DIR/$target" ]] || previous="$(cat "$FRONTEND_IMAGE_STATE_DIR/$target")"
    if [[ "$current" != "$previous" ]]; then
      log "Frontend dependency inputs changed: $target (${current:0:12}); rebuilding dependency base before service images"
      run bash "$CLOUD_DIR/scripts/build_frontend_bases.sh" --target "$target" --push --platforms "$(native_build_platform)" || return 1
    else
      log "Frontend dependency inputs unchanged: $target; base rebuild skipped"
    fi
  done
}

record_frontend_dependency_images() {
  local target current temp
  [[ "$DRY_RUN" -eq 0 ]] || return 0
  mkdir -p "$FRONTEND_IMAGE_STATE_DIR"
  for target in cloud-frontend cloud-frontend-studio; do
    current="${FRONTEND_IMAGE_PENDING[$target]:-}"
    [[ -n "$current" ]] || die "No verified frontend dependency fingerprint for $target"
    temp="$(mktemp "$FRONTEND_IMAGE_STATE_DIR/.fingerprint.XXXXXX")"
    printf '%s\n' "$current" >"$temp"
    mv "$temp" "$FRONTEND_IMAGE_STATE_DIR/$target"
  done
}

strategy_studio_dependency_fingerprint() {
  local sdk_revision="$1"
  local relative_path path file_digest
  local -a dependency_inputs=(
    "backend/pyproject.toml"
    "docker/Dockerfile.strategy-studio-base"
    "docker/install_strategy_studio_base_dependencies.py"
    "scripts/build_strategy_studio_base.sh"
    "scripts/native_build_platform.sh"
  )

  {
    printf 'platforms=%s\nshared-sdk-revision=%s\n' "$(native_build_platform)" "$sdk_revision"
    for relative_path in "${dependency_inputs[@]}"; do
      path="$CLOUD_DIR/$relative_path"
      [[ -f "$path" ]] || die "Strategy Studio dependency input is missing: $path"
      file_digest="$(sha256sum "$path" | awk '{print $1}')"
      printf '%s=%s\n' "$relative_path" "$file_digest"
    done
  } | sha256sum | awk '{print $1}'
}

refresh_strategy_studio_dependency_images() {
  local sdk_changed="$1"
  local sdk_revision="$2"
  local dependency_fingerprint="$3"
  local image_tag="sdk-${sdk_revision:0:12}"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "Strategy Studio dependency inputs changed; dependency base image would be rebuilt and pushed (fingerprint: ${dependency_fingerprint:0:12})"
    if [[ "$sdk_changed" -eq 1 ]]; then
      log "shared SDK changed; backend base image would also be rebuilt and pushed (tag: $image_tag)"
    fi
    return 0
  fi

  if [[ "$sdk_changed" -eq 1 ]]; then
    log "Shared SDK changed; rebuilding backend base image before Strategy Studio dependency base (tag: $image_tag)"
    run env PLATFORMS="$(native_build_platform)" "$ROOT_DIR/scripts/deploy/build_and_push_base.sh" --tag "$image_tag"
  else
    log "Strategy Studio dependency inputs changed without a shared SDK revision change; keeping the current backend base image."
  fi
  run "$CLOUD_DIR/scripts/build_strategy_studio_base.sh" --push --platforms "$(native_build_platform)"
}

record_strategy_studio_sdk_image_revision() {
  local sdk_revision="$1"

  run mkdir -p "$(dirname "$SDK_IMAGE_REVISION_FILE")"
  printf '%s\n' "$sdk_revision" >"$SDK_IMAGE_REVISION_FILE"
  log "Recorded Strategy Studio dependency images at shared SDK revision ${sdk_revision:0:12}"
}

record_strategy_studio_image_fingerprint() {
  local dependency_fingerprint="$1"

  run mkdir -p "$(dirname "$STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE")"
  printf '%s\n' "$dependency_fingerprint" >"$STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE"
  log "Recorded Strategy Studio dependency image fingerprint ${dependency_fingerprint:0:12}"
}

install_runtime_log_prune_task() {
  local prune_script="$ROOT_DIR/scripts/maintenance/prune_vps_runtime_logs.sh"
  local state_dir="$HOME/.local/state"
  local temp_cron current_crontab filtered_crontab

  [[ -x "$prune_script" ]] || die "runtime log prune script is missing or not executable: $prune_script"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "root cron would be installed at $RUNTIME_LOG_PRUNE_CRON_FILE"
    return 0
  fi

  mkdir -p "$state_dir"
  temp_cron="$(mktemp)"
  printf '%s\n' \
    'SHELL=/bin/bash' \
    'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
    "30 0 * * * root $prune_script >> $state_dir/prune-ati-local-runtime-logs.log 2>&1" \
    >"$temp_cron"
  run sudo install -o root -g root -m 0644 "$temp_cron" "$RUNTIME_LOG_PRUNE_CRON_FILE"
  rm -f "$temp_cron"

  current_crontab="$(crontab -l 2>/dev/null || true)"
  filtered_crontab="$(grep -v '# ati-local-runtime-log-prune' <<<"$current_crontab" || true)"
  if [[ "$current_crontab" != "$filtered_crontab" ]]; then
    printf '%s\n' "$filtered_crontab" | crontab -
    log "Removed obsolete ubuntu-user runtime log prune cron entry"
  fi
}

deploy_cloud() {
  local strategy_studio_image_changed="$1"
  local sdk_changed="$2"
  local sdk_revision="$3"
  local strategy_studio_image_fingerprint="$4"
  local compose_file="$CLOUD_DIR/docker/docker-compose.cloud-platform.yml"

  # Service env files retain deployment secrets, but tracked platform-owned
  # jobs and cross-service endpoints must be migrated on every deployment.
  run "$CLOUD_DIR/scripts/env/generate_all_envs.sh"

  # Build both browser applications explicitly. Their runtime images must be
  # Nginx production stages; the post-deploy checks below reject Vite dev HTML.
  verify_frontend_build_definitions
  verify_strategy_studio_image_definitions
  refresh_frontend_dependency_images
  if [[ "$strategy_studio_image_changed" -eq 1 ]]; then
    refresh_strategy_studio_dependency_images \
      "$sdk_changed" "$sdk_revision" "$strategy_studio_image_fingerprint"
  else
    log "Strategy Studio dependency inputs did not change; dependency base image rebuild skipped."
  fi
  run docker compose -f "$compose_file" build --pull \
    cloud-strategy-studio-service \
    cloud-frontend \
    cloud-frontend-studio \
    cloud-official-site
  run docker compose -f "$compose_file" up -d --build --force-recreate \
    cloud-platform \
    cloud-waffo-payment \
    cloud-studio-market-data \
    cloud-gateway \
    cloud-strategy-studio-service \
    cloud-agents-service \
    cloud-frontend \
    cloud-frontend-studio \
    cloud-official-site \
    cloud-service-watchdog
  # Product deployment below also applies Caddy on every full Cloud update.
  PRODUCT_SERVICES_CHANGED=1
  verify_strategy_studio_service
  verify_waffo_payment_adapter
  verify_production_frontend "Cloud Platform frontend" "http://127.0.0.1:5273/"
  verify_production_frontend "Strategy Studio frontend" "http://127.0.0.1:5274/"
  verify_production_frontend "BroYu Studio official website" "http://127.0.0.1:5272/"
  record_frontend_dependency_images
  if [[ "$sdk_changed" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
    record_strategy_studio_sdk_image_revision "$sdk_revision"
  fi
  if [[ "$strategy_studio_image_changed" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
    record_strategy_studio_image_fingerprint "$strategy_studio_image_fingerprint"
  fi
}

prune_docker_system() {
  # Keep the deployment script non-interactive when pruning unused Docker data.
  run docker system prune -f
}

# This function is inserted into the existing deployment entrypoint. The
# default full deployment path remains unchanged.
narrow_preflight_repo() {
  local name="$1" path="$2" expected="$3" observed
  [[ "$expected" =~ ^[0-9a-f]{40}$ ]] || die "$name requires an exact 40-character revision"
  [[ "$(git -C "$path" branch --show-current)" == main ]] || die "$name must be on main"
  [[ -z "$(git -C "$path" status --porcelain --ignore-submodules=all --untracked-files=all)" ]] \
    || die "$name has uncommitted work; refusing narrow update"
  if [[ "$name" == shared-sdk && "$NARROW_RETAIN_SDK" -eq 1 ]]; then
    [[ "$(repo_head "$path")" == "$expected" ]] || die "Retained SDK does not match the approved deployed revision"
    return
  fi
  if [[ "$SKIP_GIT" -eq 1 ]]; then
    observed="$(repo_head "$path")"
    [[ "$observed" == "$expected" ]] || die "$name checkout does not match the approved revision"
  else
    observed="$(git -C "$path" ls-remote origin refs/heads/main | awk 'NR == 1 {print $1}')"
    [[ "$observed" == "$expected" ]] || die "$name main moved from the approved revision"
  fi
}

narrow_update_repo() {
  local name="$1" path="$2" expected="$3" current remote
  [[ "$expected" =~ ^[0-9a-f]{40}$ ]] || die "$name requires an exact 40-character revision"
  [[ "$(git -C "$path" branch --show-current)" == main ]] || die "$name must be on main"
  [[ -z "$(git -C "$path" status --porcelain --ignore-submodules=all --untracked-files=all)" ]] \
    || die "$name has uncommitted work; refusing narrow update"
  current="$(repo_head "$path")"
  if [[ "$name" == shared-sdk && "$NARROW_RETAIN_SDK" -eq 1 ]]; then
    [[ "$current" == "$expected" ]] || die "Retained SDK does not match the approved deployed revision"
    log "shared-sdk retained at the approved deployed revision ${expected:0:12}"
    return
  fi
  if [[ "$SKIP_GIT" -eq 1 ]]; then
    [[ "$current" == "$expected" ]] || die "$name checkout does not match the approved revision"
    return
  fi
  remote="$(git -C "$path" ls-remote origin refs/heads/main | awk 'NR == 1 {print $1}')"
  [[ "$remote" == "$expected" ]] || die "$name main moved from the approved revision"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "$name would fast-forward ${current:0:12} -> ${expected:0:12}"
    return
  fi
  run git -C "$path" fetch --no-recurse-submodules origin main
  [[ "$(git -C "$path" rev-parse origin/main)" == "$expected" ]] || die "$name main moved during fetch"
  git -C "$path" merge-base --is-ancestor "$current" "$expected" || die "$name cannot fast-forward"
  run git -C "$path" merge --ff-only "$expected"
}

verify_narrow_data_image() {
  local running_image compose_image intended_image
  running_image="$(docker inspect --format '{{.Image}}' cloud-studio-market-data)"
  compose_image="$(docker compose -f "$CLOUD_DIR/docker/docker-compose.cloud-platform.yml" \
    -f "$NARROW_COMPOSE_OVERRIDE" config --images cloud-studio-market-data)"
  [[ -n "$compose_image" && "$compose_image" != *$'\n'* ]] || die "data image selection is ambiguous"
  intended_image="$(docker image inspect --format '{{.Id}}' "$compose_image")"
  [[ "$running_image" == "$intended_image" ]] || die "data dependency image changed; refusing narrow recreate"
}

verify_narrow_backend() {
  local service="$1" port="$2" attempt
  [[ "$DRY_RUN" -eq 0 ]] || { log "$service health would be verified"; return; }
  for attempt in {1..30}; do
    if docker exec "$service" python -c '
import json, sys
from urllib.request import urlopen
try:
    with urlopen("http://127.0.0.1:"+sys.argv[1]+"/healthz", timeout=5) as response:
        payload=json.load(response)
        raise SystemExit(0 if response.status==200 and payload.get("status")=="ok" else 1)
except Exception:
    raise SystemExit(1)
' "$port"; then
      log "$service health verified"
      return
    fi
    sleep 2
  done
  die "$service failed the narrow health gate; no unrelated service or cleanup action was taken"
}

deploy_market_data_studio_only() {
  local compose_file="$CLOUD_DIR/docker/docker-compose.cloud-platform.yml"
  local state_file="${NARROW_DEPLOY_STATE_FILE:-$HOME/.local/state/ati-cloud-deploy/market-data-studio-revisions}"
  local -a compose_args=(-f "$compose_file" -f "$NARROW_COMPOSE_OVERRIDE")
  [[ "$PRODUCT_SITES_ONLY" -eq 0 ]] || die "Narrow data/Studio deployment cannot include product sites"
  [[ -f "$NARROW_COMPOSE_OVERRIDE" && "$NARROW_COMPOSE_OVERRIDE" == /* ]] \
    || die "Narrow deployment requires an existing absolute public JSON Compose override"
  # Validate public configuration without rendering Compose's service secrets.
  python3 - "$NARROW_COMPOSE_OVERRIDE" <<'PY'
import json,sys
from pathlib import Path
p=json.loads(Path(sys.argv[1]).read_text())
assert set(p)=={"services"}, "narrow override cannot change global Compose settings"
assert set(p["services"])=={"cloud-studio-market-data"}, "only the data registry mount may be overridden"
s=p["services"]["cloud-studio-market-data"]
assert set(s)=={"environment","volumes"}, "narrow override contains unsupported service settings"
assert s["environment"]=={"CLOUD_STUDIO_MARKET_DATA_SOURCE_REGISTRY_FILE":"/app/source-registry.json"}
assert len(s["volumes"])==2
files={}
for v in s["volumes"]:
    assert set(v)<= {"type","source","target","read_only","bind"}
    assert v["type"]=="bind" and v["read_only"] is True
    assert v.get("bind")=={"create_host_path":False}
    source=Path(v["source"]); assert source.is_absolute() and source.exists()
    assert v["target"] not in files; files[v["target"]]=source
registry=json.loads(files["/app/source-registry.json"].read_text())
assert registry["schemaVersion"]=="studio-source-registry.v1" and len(registry["versions"])==1
version=registry["versions"][0]
import re
assert re.fullmatch(r"[A-Za-z0-9_-]+",version["sourceVersionId"]), "invalid source version path segment"
assert version["instruments"]==["etf.SPY","etf.QQQ"] and version["timeframes"]==["1m"]
assert version["startTime"]=="2021-08-01T00:00:00Z" and version["endTime"]=="2025-08-01T00:00:00Z"
target="/app/data/source-versions/"+version["sourceVersionId"]
assert version["root"]==target and set(files)=={"/app/source-registry.json",target}
assert files[target].is_dir()
assert version["attributes"]=={"provider":"ibkr","whatToShow":"TRADES","useRTH":True,
    "priceAdjustment":"splits_adjusted_dividends_unadjusted"}
PY
  # Check both repositories before mutating either one.
  narrow_preflight_repo cloud "$CLOUD_DIR" "$NARROW_CLOUD_REVISION"
  narrow_preflight_repo shared-sdk "$SDK_DIR" "$NARROW_SDK_REVISION"
  narrow_update_repo cloud "$CLOUD_DIR" "$NARROW_CLOUD_REVISION"
  narrow_update_repo shared-sdk "$SDK_DIR" "$NARROW_SDK_REVISION"
  # Data's existing image runs the verified bind-mounted Cloud and SDK source.
  # Its base dependency image is deliberately retained. Only Studio's code-only
  # image needs a build; no platform/frontend/base-image build or push occurs.
  if [[ "$DRY_RUN" -eq 0 ]]; then
    docker inspect --format '{{json .Mounts}}' cloud-studio-market-data \
      | python3 -c 'import json,sys;from pathlib import Path
mounts=json.load(sys.stdin)
expected={"/app":sys.argv[1],"/app/packages/ati-shared-sdk":sys.argv[2]}
for target,source in expected.items():
    assert any(m.get("Destination")==target and Path(m.get("Source","")).resolve()==Path(source).resolve() for m in mounts), "data source bind mount mismatch"
' "$CLOUD_DIR" "$SDK_DIR"
  fi
  [[ "$DRY_RUN" -eq 1 ]] || verify_narrow_data_image
  run docker compose "${compose_args[@]}" build cloud-strategy-studio-service
  [[ "$DRY_RUN" -eq 1 ]] || verify_narrow_data_image
  run docker compose "${compose_args[@]}" up -d --no-deps --no-build --pull never --force-recreate \
    cloud-studio-market-data cloud-strategy-studio-service
  verify_narrow_backend cloud-studio-market-data 8116
  verify_narrow_backend cloud-strategy-studio-service 8112
  if [[ "$DRY_RUN" -eq 0 ]]; then
    mkdir -p "$(dirname "$state_file")"
    printf 'cloud %s\nshared-sdk %s\n' "$NARROW_CLOUD_REVISION" "$NARROW_SDK_REVISION" >"$state_file"
  fi
  log "Narrow data/Studio deployment finished; cron, prune, env generation, image push and other services were not invoked."
}

deploy_runtime_sdk_only() {
  local compose_file="$CLOUD_DIR/docker/docker-compose.cloud-platform.yml"
  local worker expected_runtime recovery_command attempt runtime_ready
  local -a workers=()
  [[ "$MARKET_DATA_STUDIO_ONLY" -eq 0 && "$PRODUCT_SITES_ONLY" -eq 0 ]] \
    || die "SDK runtime deployment cannot be combined with another deployment mode"
  narrow_preflight_repo cloud "$CLOUD_DIR" "$NARROW_CLOUD_REVISION"
  narrow_preflight_repo shared-sdk "$SDK_DIR" "$NARROW_SDK_REVISION"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    # Stop dispatch before changing bind-mounted executable sources. Active or
    # queued research must finish first; never cancel a job to deploy this fix.
    docker exec cloud-strategy-studio-service python -c '
import json
from urllib.request import urlopen
with urlopen("http://127.0.0.1:8112/strategy-studio/workers",timeout=10) as r:
    p=json.load(r)
queues=p.get("queues") or {}
assert not p.get("items"), "Studio has active worker jobs; retry after they finish"
assert not any(q.get("activeJobs") or q.get("activeJobId") or q.get("queued") for q in queues.values()), "Studio has active or queued work"
'
    while IFS= read -r worker; do
      [[ "$worker" =~ ^cloud-strategy-studio-worker-[0-9]+$ ]] && workers+=("$worker")
    done < <(docker ps --format '{{.Names}}')
  fi
  # A build or update error must not leave an otherwise usable Studio stopped.
  printf -v recovery_command '%q ' docker start cloud-strategy-studio-service "${workers[@]}"
  trap 'deploy_status=$?; if [[ "$deploy_status" -ne 0 && "$DRY_RUN" -eq 0 ]]; then '"$recovery_command"' || true; fi; exit "$deploy_status"' EXIT
  run docker stop cloud-strategy-studio-service
  for worker in "${workers[@]-}"; do [[ -z "$worker" ]] || run docker stop "$worker"; done
  narrow_update_repo cloud "$CLOUD_DIR" "$NARROW_CLOUD_REVISION"
  narrow_update_repo shared-sdk "$SDK_DIR" "$NARROW_SDK_REVISION"
  if [[ "$NARROW_STUDIO_FRONTEND" -eq 1 ]]; then
    run docker compose -f "$compose_file" build cloud-frontend-studio
  fi
  run docker compose -f "$compose_file" build cloud-strategy-studio-service
  run docker compose -f "$compose_file" up -d --no-deps --no-build --pull never --force-recreate \
    cloud-studio-market-data cloud-strategy-studio-service
  verify_narrow_backend cloud-studio-market-data 8116
  verify_strategy_studio_service
  if [[ "$NARROW_STUDIO_FRONTEND" -eq 1 ]]; then
    run docker compose -f "$compose_file" up -d --no-deps --no-build --pull never --force-recreate cloud-frontend-studio
    verify_production_frontend "Strategy Studio frontend" "http://127.0.0.1:5274/"
  fi
  for worker in "${workers[@]-}"; do
      [[ -n "$worker" ]] || continue
    # Both Cloud and SDK are readonly/source bind mounts for these workers.
    # Restart the previous active set; do not enlarge the configured pool.
    run docker start "$worker"
    verify_narrow_backend "$worker" 8112
  done
  if [[ "$DRY_RUN" -eq 0 ]]; then
    expected_runtime="$(docker exec cloud-strategy-studio-service python -c 'import json;from urllib.request import urlopen;print(json.load(urlopen("http://127.0.0.1:8112/healthz",timeout=5))["workerRuntimeVersion"])')"
    for worker in "${workers[@]-}"; do
      [[ -n "$worker" ]] || continue
      runtime_ready=0
      for attempt in {1..30}; do
        if docker exec "$worker" python -c 'import json,sys;from urllib.request import urlopen;p=json.load(urlopen("http://127.0.0.1:8112/healthz",timeout=5));assert p["status"]=="ok" and p["workerRuntimeVersion"]==sys.argv[1],"worker runtime drift"' "$expected_runtime"; then
          runtime_ready=1
          break
        fi
        sleep 2
      done
      [[ "$runtime_ready" -eq 1 ]] || die "$worker failed the runtime identity gate"
    done
    mkdir -p "$HOME/.local/state/ati-cloud-deploy"
    printf 'cloud %s\nshared-sdk %s\nruntime %s\n' "$NARROW_CLOUD_REVISION" "$NARROW_SDK_REVISION" "$expected_runtime" \
      > "$HOME/.local/state/ati-cloud-deploy/runtime-sdk-revisions"
  fi
  log "Runtime SDK deployment complete; active Studio workers share the process-frozen runtime identity."
}

main() {
  if [[ "$OPTIONS_ONLY" -eq 1 ]]; then
    update_repo root "$ROOT_DIR" main >/dev/null
    refresh_deploy_entrypoint
    source "$ROOT_DIR/scripts/deploy/deploy_options_vps.sh"
    deploy_options_vps
    return
  fi
  if [[ "$RUNTIME_SDK_ONLY" -eq 1 ]]; then
    deploy_runtime_sdk_only
    return
  fi
  if [[ "$MARKET_DATA_STUDIO_ONLY" -eq 1 ]]; then
    deploy_market_data_studio_only
    return
  fi
  if [[ "$PRODUCT_SITES_ONLY" -eq 1 ]]; then
    update_product_sites_only
    return
  fi
  source "${ROOT_DIR}/scripts/deploy/native_build_platform.sh"
  local root_before cloud_before sdk_before ib_before website_before
  local root_after cloud_after sdk_after ib_after website_after
  local sdk_image_revision="" strategy_studio_image_fingerprint=""
  local strategy_studio_image_fingerprint_after=""
  local submodules_before submodules_after changed=0 sdk_changed=0
  local strategy_studio_image_changed=0 website_present=0
  ensure_external_repo_links
  if [[ -d "$WEBSITE_DIR/.git" || -f "$WEBSITE_DIR/.git" ]]; then
    website_present=1
  fi
  ensure_website_repo
  root_before="$(repo_head "$ROOT_DIR")"
  cloud_before="$(repo_head "$CLOUD_DIR")"
  sdk_before="$(repo_head "$SDK_DIR")"
  ib_before="$(repo_head "$IB_DIR")"
  website_before="$([[ "$website_present" -eq 1 ]] && repo_head "$WEBSITE_DIR" || true)"
  submodules_before="$(submodule_state "$ROOT_DIR")"
  root_after="$(update_repo root "$ROOT_DIR" main | tail -n 1)"
  refresh_deploy_entrypoint
  update_root_submodules
  sdk_after="$(update_repo shared-sdk "$SDK_DIR" main | tail -n 1)"
  cloud_after="$(update_repo cloud "$CLOUD_DIR" main | tail -n 1)"
  update_product_sites "$cloud_after"
  repair_known_public_release_drift
  ib_after="$(update_repo public-ib "$IB_DIR" main | tail -n 1)"
  if [[ "$website_present" -eq 1 ]]; then
    website_after="$(update_repo official-website "$WEBSITE_DIR" "$WEBSITE_BRANCH" | tail -n 1)"
  else
    website_after="$(remote_branch_head "$WEBSITE_REPOSITORY_URL" "$WEBSITE_BRANCH")"
    [[ -n "$website_after" ]] || die "Unable to resolve official website branch $WEBSITE_BRANCH"
  fi
  install_runtime_log_prune_task
  ensure_external_repo_links
  verify_all_submodules
  submodules_after="$(submodule_state "$ROOT_DIR")"

  if [[ "$root_before" != "$root_after" \
    || "$cloud_before" != "$cloud_after" \
    || "$sdk_before" != "$sdk_after" \
    || "$submodules_before" != "$submodules_after" \
    || "$website_before" != "$website_after" ]]; then
    changed=1
  fi
  if [[ -f "$SDK_IMAGE_REVISION_FILE" ]]; then
    sdk_image_revision="$(tr -d '[:space:]' <"$SDK_IMAGE_REVISION_FILE")"
  fi
  if [[ "$sdk_image_revision" != "$sdk_after" ]]; then
    sdk_changed=1
    changed=1
    log "shared SDK image revision changed: ${sdk_image_revision:-unrecorded} -> ${sdk_after:0:12}"
  fi
  strategy_studio_image_fingerprint_after="$(strategy_studio_dependency_fingerprint "$sdk_after")"
  if [[ -f "$STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE" ]]; then
    strategy_studio_image_fingerprint="$(tr -d '[:space:]' <"$STRATEGY_STUDIO_IMAGE_FINGERPRINT_FILE")"
  fi
  if [[ "$strategy_studio_image_fingerprint" != "$strategy_studio_image_fingerprint_after" ]]; then
    strategy_studio_image_changed=1
    changed=1
    log "Strategy Studio dependency image fingerprint changed: ${strategy_studio_image_fingerprint:-unrecorded} -> ${strategy_studio_image_fingerprint_after:0:12}"
  fi
  if frontend_dependency_images_changed; then
    changed=1
  fi
  if [[ "$ib_before" != "$ib_after" ]]; then
    log "public IB repository changed; cloud deployment remains unaffected"
  fi
  if [[ "$FORCE_DEPLOY" -eq 1 || "$changed" -eq 1 ]]; then
    deploy_cloud "$strategy_studio_image_changed" "$sdk_changed" "$sdk_after" \
      "$strategy_studio_image_fingerprint_after"
  else
    log "No cloud repository change; cloud containers were not redeployed."
  fi
  if [[ "$PRODUCT_SITES_CHANGED" -eq 1 || "$PRODUCT_SERVICES_CHANGED" -eq 1 || "$FORCE_DEPLOY" -eq 1 ]]; then
    deploy_product_sites
  else
    log "No product website change; the three product sites were not redeployed."
  fi
  # Keep Options in the regular update flow even when Cloud has no changes.
  # The separate project fingerprints its own committed build inputs and SDK.
  if [[ -f "${OPTIONS_RUNTIME_DIR:-$HOME/ati-options-runtime}/options.env" ]]; then
    source "$ROOT_DIR/scripts/deploy/deploy_options_vps.sh"
    deploy_options_vps
  fi
  if [[ "$FORCE_DEPLOY" -eq 1 || "$changed" -eq 1 ]]; then
    prune_docker_system
  fi
  run docker ps --format "table {{.Names}}\t{{.Status}}"
  log "Cloud deployment finished. log=$LOG_FILE"
}

main "$@"

