#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/retry_network.sh"
source "${SCRIPT_DIR}/native_build_platform.sh"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
SDK_DIR="${ATI_SHARED_SDK_DIR:-$(cd "${PROJECT_ROOT}/.." && pwd)/ati-shared-sdk}"
[[ -f "${SDK_DIR}/pyproject.toml" ]] || {
  echo "ATI shared SDK not found: ${SDK_DIR}" >&2
  exit 1
}
PUBLIC_DIR="${ATI_PUBLIC_SOURCE_DIR:-${PROJECT_ROOT}/public}"
ORCHESTRATOR_DIR="${ATI_WORKER_ORCHESTRATOR_DIR:-$(cd "${PROJECT_ROOT}/.." && pwd)/ati-worker-orchestrator}"
[[ -f "$PUBLIC_DIR/Dockerfile.local-tools" && -f "$PUBLIC_DIR/Dockerfile.trading-connector" && -f "$ORCHESTRATOR_DIR/pyproject.toml" ]] || {
  echo 'Local tools release requires public Dockerfiles and worker-orchestrator sources.' >&2; exit 1
}
CLOUD_DIR="${ATI_CLOUD_SOURCE_DIR:-$(cd "${PROJECT_ROOT}/.." && pwd)/cloud}"
[[ -f "$CLOUD_DIR/docker/Dockerfile.local-research" ]] || {
  echo "Native local research Dockerfile not found: $CLOUD_DIR" >&2; exit 1
}
cd "$PROJECT_ROOT"

OWNER="${GHCR_USERNAME:-winglight}"
VERSION=""
CURRENT_VERSION=""
TAG="${IMAGE_TAG:-}"
PLATFORMS="${PLATFORMS:-$(native_build_platform)}"
BASE_IMAGE="${BASE_IMAGE:-}"
BASE_IMAGE_EXPLICIT=0
PUSH=1
PRUNE_KEEP="${PRUNE_KEEP_VERSIONS:-1}"
NO_PRUNE="${NO_PRUNE:-0}"

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/build_and_push_public_images.sh [options]

Options:
  --owner <name>        GHCR owner or org. Default: $GHCR_USERNAME or winglight.
  --version <version>   Image version to publish. Required unless --current-version or IMAGE_TAG is set.
  --current-version <v> Bump the patch version from the currently published version.
  --tag <tag>           Alias for --version.
  --platforms <list>    Buildx platforms. Default: native build-host architecture.
  --base-image <image>  Private builder base image available to the maintainer.
  --prune-keep <count>  Keep newest N GHCR package versions for this tag after push. Default: 1.
  --prune               Run GHCR duplicate cleanup after push. Enabled by default.
  --no-prune            Skip GHCR duplicate cleanup after push.
  --load                Build locally for the current platform instead of pushing.

This script builds trading images, SDK offline tools and the trading connector for the
public installer, including the allowlisted native local research executor.
It does not publish Cloud servers, Agents, AI Model Ops or News.
BUILDER_NAME (or BUILDX_BUILDER) selects the persistent builder. Default:
algo-trader-builder. The script never changes the global builder selection.
Unchanged base inputs reuse a build-<fingerprint> image and receive the release
tag without rebuilding the index. --base-image bypasses automatic base builds.
Versioned single-platform releases leave the shared base:latest unchanged.
EOF
}

bump_patch() {
  local version="$1"
  local major minor patch
  IFS='.' read -r major minor patch <<<"$version"
  major="${major:-0}"
  minor="${minor:-0}"
  patch="${patch:-0}"
  patch=$((patch + 1))
  if [ "$patch" -ge 100 ]; then
    patch=0
    minor=$((minor + 1))
  fi
  printf '%s.%s.%s\n' "$major" "$minor" "$patch"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --owner)
      OWNER="$2"
      shift 2
      ;;
    --version)
      VERSION="$2"
      shift 2
      ;;
    --current-version)
      CURRENT_VERSION="$2"
      shift 2
      ;;
    --tag)
      VERSION="$2"
      shift 2
      ;;
    --platforms)
      PLATFORMS="$2"
      shift 2
      ;;
    --base-image)
      BASE_IMAGE="$2"
      BASE_IMAGE_EXPLICIT=1
      shift 2
      ;;
    --prune-keep)
      PRUNE_KEEP="$2"
      shift 2
      ;;
    --prune)
      NO_PRUNE=0
      shift
      ;;
    --no-prune)
      NO_PRUNE=1
      shift
      ;;
    --load)
      PUSH=0
      PLATFORMS="$(native_build_platform)"
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [ -n "$VERSION" ]; then
  TAG="$VERSION"
elif [ -n "$CURRENT_VERSION" ]; then
  TAG="$(bump_patch "$CURRENT_VERSION")"
fi
if [ -n "$BASE_IMAGE" ]; then
  BASE_IMAGE_EXPLICIT=1
else
  BASE_IMAGE="ghcr.io/${OWNER}/algo-trader/algo-trader-base:${TAG}"
fi

if [ -z "$TAG" ]; then
  echo "Image version is required. Pass --version <version>, --current-version <published-version>, or set IMAGE_TAG." >&2
  exit 1
fi

if ! [[ "$PRUNE_KEEP" =~ ^[0-9]+$ ]]; then
  echo "--prune-keep must be a non-negative integer." >&2
  exit 1
fi

if [ "$PUSH" -eq 1 ] && [ "$NO_PRUNE" -eq 0 ] && command -v gh >/dev/null 2>&1; then
  AUTH_STATUS="$(gh auth status 2>&1 || true)"
  if ! printf '%s\n' "$AUTH_STATUS" | grep -Eq 'read:packages|write:packages|delete:packages' || ! printf '%s\n' "$AUTH_STATUS" | grep -q 'delete:packages'; then
    echo "GHCR cleanup requires package read access and delete:packages." >&2
    echo "Current GitHub CLI auth status:" >&2
    printf '%s\n' "$AUTH_STATUS" >&2
    echo "Run: gh auth refresh -h github.com -s write:packages -s delete:packages" >&2
    echo "Or rerun this script with --no-prune to skip cleanup." >&2
    exit 1
  fi
fi

python3 "${SCRIPT_DIR}/check_report_archive_schema.py" --public-dir "${ATI_PUBLIC_SOURCE_DIR:-${PROJECT_ROOT}/public}"
python3 "${SCRIPT_DIR}/check_service_imports.py"

if ! docker buildx version >/dev/null 2>&1; then
  echo "Docker Buildx is required." >&2
  exit 1
fi

echo "Preparing to build public images version: ${TAG}"
echo "Using backend base image: ${BASE_IMAGE}"

# Public images are built from the private source tree below. Refreshing the
# separately versioned public repository is not part of an image build and, on
# the VPS, PROJECT_ROOT/public is a link to the algo-trader-ib worktree. Running
# update_public_files.sh here used to leave that repository dirty after every
# scheduled release and block the next guarded deployment.

if command -v gh >/dev/null 2>&1; then
  gh auth token | docker login ghcr.io -u "$OWNER" --password-stdin >/dev/null 2>&1 || true
fi

# Reuse the VPS builder that holds the existing release cache. Merely
# inspecting a named builder does not select it for subsequent builds.
BUILDER_NAME="${BUILDER_NAME:-${BUILDX_BUILDER:-algo-trader-builder}}"
if ! docker buildx inspect "$BUILDER_NAME" >/dev/null 2>&1; then
  docker buildx create --name "$BUILDER_NAME" --driver docker-container >/dev/null
fi
docker buildx inspect "$BUILDER_NAME" --bootstrap >/dev/null
echo "Using public image builder: ${BUILDER_NAME}; platforms: ${PLATFORMS}"

run_image_build() {
  local label="$1" started_seconds="$SECONDS" rc result
  shift
  echo "Build started: ${label} started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if retry_network "$label" "$@"; then
    rc=0
    result=success
  else
    rc=$?
    result=failed
  fi
  echo "Build finished: ${label} status=${result} elapsed_seconds=$((SECONDS - started_seconds)) finished_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  return "$rc"
}

if [ "$BASE_IMAGE_EXPLICIT" -eq 0 ]; then
  base_latest="ghcr.io/${OWNER}/algo-trader/algo-trader-base:latest"
  # Studio's separate dependency build manages base:latest. Versioned trading
  # releases use their own immutable base instead of updating that shared tag.
  publish_base_latest=0
  if [[ ",${PLATFORMS}," == *,linux/amd64,* && ",${PLATFORMS}," == *,linux/arm64,* ]]; then
    publish_base_latest=1
  fi
  base_cache_image=""
  base_reused=0
  if [ "$PUSH" -eq 1 ]; then
    base_key="$(python3 "${SCRIPT_DIR}/public_base_fingerprint.py" --platforms "$PLATFORMS")"
    base_cache_image="ghcr.io/${OWNER}/algo-trader/algo-trader-base:build-${base_key}"
    if docker buildx imagetools inspect "$base_cache_image" >/dev/null 2>&1; then
      # Copy the existing index, including provenance, rather than emitting a
      # new index for unchanged layers on every release.
      alias_args=(docker buildx imagetools create --prefer-index=false -t "$BASE_IMAGE")
      if [ "$TAG" != "latest" ] && [ "$publish_base_latest" -eq 1 ]; then
        alias_args+=(-t "$base_latest")
      fi
      alias_args+=("$base_cache_image")
      run_image_build "Reuse base ${base_cache_image}" "${alias_args[@]}"
      BASE_IMAGE="$base_cache_image"
      base_reused=1
    fi
  fi
  if [ "$base_reused" -eq 0 ]; then
    echo "Building ${BASE_IMAGE} from the current Dockerfile.base"
    base_args=(docker buildx build --builder "$BUILDER_NAME" --platform "$PLATFORMS" -f docker/Dockerfile.base -t "$BASE_IMAGE")
    if [ "$TAG" != "latest" ] && [ "$publish_base_latest" -eq 1 ]; then
      base_args+=(-t "$base_latest")
    fi
    if [ "$PUSH" -eq 1 ]; then
      base_args+=(-t "$base_cache_image")
      base_args+=(--push)
    else
      base_args+=(--load)
    fi
    base_args+=(.)
    run_image_build "Build/push ${BASE_IMAGE}" "${base_args[@]}"
    if [ -n "$base_cache_image" ]; then BASE_IMAGE="$base_cache_image"; fi
  fi
else
  echo "Using explicitly supplied base image without rebuilding it: ${BASE_IMAGE}"
fi

services=(
  "backend|docker/Dockerfile"
  "broker-runner-service|docker/Dockerfile.broker_runner"
  "account-service|docker/Dockerfile.account"
  "orders-service|docker/Dockerfile.orders"
  "market-data-service|docker/Dockerfile.market_data"
  "risk-service|docker/Dockerfile.risk"
  "strategy-spec-service|docker/Dockerfile.strategy-spec-service"
  "audit-service|docker/Dockerfile.audit-service"
  "screeners-service|docker/Dockerfile.screeners"
  "frontend|docker/Dockerfile.frontend"
)

for item in "${services[@]}"; do
  image="${item%%|*}"
  dockerfile="${item##*|}"
  target="ghcr.io/${OWNER}/algo-trader/${image}:${TAG}"
  latest="ghcr.io/${OWNER}/algo-trader/${image}:latest"

  echo "Building ${target}"
  args=(docker buildx build --builder "$BUILDER_NAME" --platform "$PLATFORMS" -f "$dockerfile" -t "$target")
  if [ "$TAG" != "latest" ]; then
    args+=(-t "$latest")
  fi
  if [ "$image" != "frontend" ]; then
    args+=(--build-context "ati_shared_sdk=${SDK_DIR}")
    args+=(--build-arg "BASE_IMAGE=${BASE_IMAGE}")
    if [ "$image" = "backend" ]; then
      args+=(--build-arg "APP_VERSION=${TAG}")
    fi
  else
    args+=(--build-arg "APP_VERSION=${TAG}")
    # Public authentication is mandatory. The frontend source tree contains a
    # local-development .env that enables anonymous sessions, so override it
    # explicitly at image build time to keep frontend and backend auth aligned.
    args+=(--build-arg "VITE_ALLOW_ANONYMOUS_ACCESS=false")
    args+=(--build-arg "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true")
  fi
  if [ "$PUSH" -eq 1 ]; then
    args+=(--push)
  else
    args+=(--load)
  fi
  args+=(.)
  run_image_build "Build/push ${target}" "${args[@]}"
done

# Only the authorized SDK/orchestrator runtimes are distributed, never Cloud backend.
for component in local-tools trading-connector; do
  target="ghcr.io/${OWNER}/algo-trader/ati-${component}:${TAG}"
  args=(docker buildx build --builder "$BUILDER_NAME" --platform "$PLATFORMS"
    -f "$PUBLIC_DIR/Dockerfile.${component}" -t "$target")
  if [ "$component" = local-tools ]; then
    args+=(--build-context "ati_shared_sdk=${SDK_DIR}")
  else
    args+=(--build-context "ati_worker_orchestrator=${ORCHESTRATOR_DIR}")
  fi
  [ "$TAG" = latest ] || args+=(-t "ghcr.io/${OWNER}/algo-trader/ati-${component}:latest")
  if [ "$PUSH" -eq 1 ]; then args+=(--push); else args+=(--load); fi
  args+=("$PUBLIC_DIR")
  run_image_build "Build/push ${target}" "${args[@]}"
done

# Build with private sources, but COPY only the validated execution allowlist
# into the final image. The Cloud API/management source must not be distributed.
target="ghcr.io/${OWNER}/algo-trader/ati-local-research:${TAG}"
args=(docker buildx build --builder "$BUILDER_NAME" --platform "$PLATFORMS"
  -f "$CLOUD_DIR/docker/Dockerfile.local-research" -t "$target"
  --build-context "ati_shared_sdk=${SDK_DIR}"
  --build-context "ati_worker_orchestrator=${ORCHESTRATOR_DIR}")
[ "$TAG" = latest ] || args+=(-t "ghcr.io/${OWNER}/algo-trader/ati-local-research:latest")
if [ "$PUSH" -eq 1 ]; then args+=(--push); else args+=(--load); fi
args+=("$CLOUD_DIR")
run_image_build "Build/push ${target}" "${args[@]}"

if [ "$PUSH" -eq 1 ] && [ "$NO_PRUNE" -eq 0 ]; then
  echo "Pruning duplicate GHCR package versions for tag: ${TAG}"
  bash "${PROJECT_ROOT}/scripts/deploy/prune_public_image_versions.sh" \
    --owner "$OWNER" \
    --tag "$TAG" \
    --keep "$PRUNE_KEEP" \
    --keep-untagged
fi

echo "Public image build complete."


