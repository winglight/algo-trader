#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "$PROJECT_ROOT"

USERNAME=""
TAG=""
PLATFORMS="linux/amd64,linux/arm64"
VERSION=""
CURRENT_VERSION=""
DEFAULT_VERSION="0.0.1"
PRUNE_KEEP=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --username)
      USERNAME="$2"
      shift 2
      ;;
    --tag)
      TAG="$2"
      shift 2
      ;;
    --platforms)
      PLATFORMS="$2"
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
    --prune-keep)
      PRUNE_KEEP="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "$USERNAME" ]]; then
  if command -v gh >/dev/null 2>&1; then
    USERNAME="$(gh api user --jq '.login' 2>/dev/null || echo '')"
  fi
fi

if [[ -z "$USERNAME" ]]; then
  echo "Missing --username" >&2
  exit 1
fi

bump_patch() {
  local v="$1"
  IFS='.' read -r MAJ MIN PAT <<<"$v"
  MAJ="${MAJ:-0}"; MIN="${MIN:-0}"; PAT="${PAT:-0}"
  PAT=$((PAT+1))
  echo "${MAJ}.${MIN}.${PAT}"
}

ghcr_prune_tag_versions() {
  local owner="$1"
  local package="$2"
  local tag="$3"
  local keep_count="${4:-1}"
  if ! command -v gh >/dev/null 2>&1; then
    return 0
  fi
  if ! command -v jq >/dev/null 2>&1; then
    return 0
  fi
  local enc base
  enc="${package//\//%2F}"
  if gh api "/users/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    base="/users/${owner}/packages/container/${enc}/versions"
  elif gh api "/orgs/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    base="/orgs/${owner}/packages/container/${enc}/versions"
  else
    return 0
  fi
  local ids
  ids=$(gh api "${base}?per_page=100" | jq -r --arg TAG "$tag" --argjson KEEP "$keep_count" '
    map(select(.metadata.container.tags[]? == $TAG))
    | sort_by(.created_at) | reverse
    | (.[ $KEEP: ] // [])
    | .[]?.id
  ' 2>/dev/null || true)
  if [[ -z "$ids" ]]; then
    return 0
  fi
  while IFS= read -r vid; do
    [[ -z "$vid" ]] && continue
    gh api -X DELETE "${base}/${vid}" >/dev/null 2>&1 || true
  done <<<"$ids"
}

if [[ -n "$VERSION" ]]; then
  TAG="$VERSION"
elif [[ -n "$CURRENT_VERSION" ]]; then
  TAG="$(bump_patch "$CURRENT_VERSION")"
else
  TAG="$DEFAULT_VERSION"
fi

echo "Preparing to build and push service images version: $TAG"

if command -v gh >/dev/null 2>&1; then
  gh auth token | docker login ghcr.io -u "$USERNAME" --password-stdin >/dev/null 2>&1 || true
fi

if docker buildx version >/dev/null 2>&1; then
  BUILDER_NAME="algo-trader-builder"
  docker buildx inspect "$BUILDER_NAME" >/dev/null 2>&1 || docker buildx create --name "$BUILDER_NAME" --use >/dev/null 2>&1 || docker buildx use default >/dev/null 2>&1 || true
  docker buildx inspect --bootstrap >/dev/null 2>&1 || true
  docker run --privileged --rm tonistiigi/binfmt --install arm64 >/dev/null 2>&1 || true
else
  echo "Docker Buildx not available" >&2
  exit 1
fi

printf "%s\n" "$USERNAME" | python3 "$PROJECT_ROOT/scripts/deploy/update_dockerfiles.py" >/dev/null 2>&1 || true

services=(
  backend
  account-service
  orders-service
  market-data-service
  risk-service
  strategy-service
  frontend
)

dockerfiles=(
  docker/Dockerfile
  docker/Dockerfile.account
  docker/Dockerfile.orders
  docker/Dockerfile.market_data
  docker/Dockerfile.risk
  docker/Dockerfile.strategy
  docker/Dockerfile.frontend
)

for i in "${!services[@]}"; do
  svc="${services[$i]}"
  df="${dockerfiles[$i]}"
  image="ghcr.io/${USERNAME}/algo-trader/${svc}:${TAG}"
  image_latest="ghcr.io/${USERNAME}/algo-trader/${svc}:latest"
  ghcr_prune_tag_versions "$USERNAME" "algo-trader/${svc}" "$TAG" "$PRUNE_KEEP"
  if [[ "$svc" == "frontend" ]]; then
    api_base="${VITE_API_BASE_URL:-http://backend:8000}"
    ws_url="${VITE_WS_URL:-ws://backend:8000/ws}"
    docker buildx build \
      --platform "$PLATFORMS" \
      -f "$df" \
      -t "$image" \
      -t "$image_latest" \
      --build-arg VITE_API_BASE_URL="$api_base" \
      --build-arg VITE_WS_URL="$ws_url" \
      --build-arg APP_VERSION="$TAG" \
      --push \
      .
  else
    docker buildx build \
      --platform "$PLATFORMS" \
      -f "$df" \
      -t "$image" \
      -t "$image_latest" \
      --push \
      .
  fi
  ghcr_prune_tag_versions "$USERNAME" "algo-trader/${svc}" "$TAG" 1
done

echo "done"
