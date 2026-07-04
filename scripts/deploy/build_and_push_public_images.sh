#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "$PROJECT_ROOT"

OWNER="${GHCR_USERNAME:-winglight}"
TAG="${IMAGE_TAG:-latest}"
PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"
BASE_IMAGE="${BASE_IMAGE:-ghcr.io/winglight/algo-trader/algo-trader-base:latest}"
PUSH=1

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/build_and_push_public_images.sh [options]

Options:
  --owner <name>        GHCR owner or org. Default: $GHCR_USERNAME or winglight.
  --tag <tag>           Image tag to publish. Default: latest.
  --platforms <list>    Buildx platforms. Default: linux/amd64,linux/arm64.
  --base-image <image>  Private builder base image available to the maintainer.
  --load                Build locally for the current platform instead of pushing.

This script only builds images required by public/docker-compose.yml. It does
not build or publish cloud, Agents, AI Model Ops, or News images.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --owner)
      OWNER="$2"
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
    --base-image)
      BASE_IMAGE="$2"
      shift 2
      ;;
    --load)
      PUSH=0
      PLATFORMS="linux/$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')"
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

if ! docker buildx version >/dev/null 2>&1; then
  echo "Docker Buildx is required." >&2
  exit 1
fi

if command -v gh >/dev/null 2>&1; then
  gh auth token | docker login ghcr.io -u "$OWNER" --password-stdin >/dev/null 2>&1 || true
fi

BUILDER_NAME="${BUILDER_NAME:-algo-trader-public-builder}"
docker buildx inspect "$BUILDER_NAME" >/dev/null 2>&1 || docker buildx create --name "$BUILDER_NAME" --use >/dev/null 2>&1 || docker buildx use default >/dev/null 2>&1 || true
docker buildx inspect --bootstrap >/dev/null 2>&1 || true

services=(
  "backend|docker/Dockerfile"
  "broker-runner-service|docker/Dockerfile.broker_runner"
  "account-service|docker/Dockerfile.account"
  "orders-service|docker/Dockerfile.orders"
  "market-data-service|docker/Dockerfile.market_data"
  "risk-service|docker/Dockerfile.risk"
  "sim-service|docker/Dockerfile.sim"
  "strategy-spec-service|docker/Dockerfile.strategy-spec-service"
  "strategy-service|docker/Dockerfile.strategy"
  "frontend|docker/Dockerfile.frontend"
)

for item in "${services[@]}"; do
  image="${item%%|*}"
  dockerfile="${item##*|}"
  target="ghcr.io/${OWNER}/algo-trader/${image}:${TAG}"
  latest="ghcr.io/${OWNER}/algo-trader/${image}:latest"

  echo "Building ${target}"
  args=(docker buildx build --platform "$PLATFORMS" -f "$dockerfile" -t "$target")
  if [ "$TAG" != "latest" ]; then
    args+=(-t "$latest")
  fi
  if [ "$image" != "frontend" ]; then
    args+=(--build-arg "BASE_IMAGE=${BASE_IMAGE}")
  else
    args+=(--build-arg "APP_VERSION=${TAG}")
  fi
  if [ "$PUSH" -eq 1 ]; then
    args+=(--push)
  else
    args+=(--load)
  fi
  args+=(.)
  "${args[@]}"
done

echo "Public image build complete."
