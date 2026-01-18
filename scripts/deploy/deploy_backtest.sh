#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

usage() {
  cat <<'USAGE'
Usage: scripts/deploy/deploy_backtest.sh [options]

Build and optionally deploy the backtest service container image.

Options:
  --tag <name>          Override the image tag (default: algo-trader/backtest:latest)
  --registry <name>    Prefix the image with a registry (e.g. ghcr.io/org)
  --platform <value>   Target platform for the build (passed to docker build)
  --push               Push the resulting image to the registry after a successful build
  --compose-up         Run "docker compose up -d backtest-service" after building
  -h, --help           Show this help message

Environment overrides:
  BACKTEST_IMAGE_TAG     Default image tag (overrides --tag default)
  BACKTEST_REGISTRY      Default registry prefix (overrides --registry default)
USAGE
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
cd "$project_root"

default_tag="${BACKTEST_IMAGE_TAG:-algo-trader/backtest:latest}"
registry_prefix="${BACKTEST_REGISTRY:-}"
platform=""
push_image=0
compose_up=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)
      tag_override="$2"
      default_tag="$tag_override"
      shift 2
      ;;
    --registry)
      registry_prefix="$2"
      shift 2
      ;;
    --platform)
      platform="$2"
      shift 2
      ;;
    --push)
      push_image=1
      shift 1
      ;;
    --compose-up)
      compose_up=1
      shift 1
      ;;
    -h|--help)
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

image_tag="$default_tag"
if [[ -n "$registry_prefix" ]]; then
  image_tag="${registry_prefix%/}/$image_tag"
fi

build_args=(docker build)
if [[ -n "$platform" ]]; then
  build_args+=("--platform" "$platform")
fi
build_args+=("-f" "docker/backtest_service.dockerfile" "-t" "$image_tag" ".")

echo "[deploy-backtest] Building image $image_tag"
"${build_args[@]}"

echo "[deploy-backtest] Image built successfully"

if [[ $push_image -eq 1 ]]; then
  echo "[deploy-backtest] Pushing $image_tag"
  docker push "$image_tag"
fi

if [[ $compose_up -eq 1 ]]; then
  echo "[deploy-backtest] Starting backtest-service via docker compose"
  docker compose up -d backtest-service
fi

echo "[deploy-backtest] Done"
