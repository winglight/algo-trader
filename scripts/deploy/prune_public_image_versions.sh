#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "$PROJECT_ROOT"

OWNER="${GHCR_USERNAME:-winglight}"
TAG="${IMAGE_TAG:-}"
VERSION=""
CURRENT_VERSION=""
KEEP="${KEEP_VERSIONS:-1}"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/prune_public_image_versions.sh [options]

Options:
  --owner <name>           GHCR owner or org. Default: $GHCR_USERNAME or winglight.
  --version <version>      Target image version to prune. Required unless --current-version or IMAGE_TAG is set.
  --current-version <v>    Alias source version; the script will prune duplicates of this version.
  --tag <tag>              Alias for --version.
  --keep <count>           Keep newest N package versions for the same tag. Default: 1.
  --dry-run                Print matching versions without deleting them.
  --help, -h               Show this help.

This script targets the same public GHCR packages published by
scripts/deploy/build_and_push_public_images.sh and deletes older duplicate
package versions that still carry the same tag.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --owner)
      OWNER="$2"
      shift 2
      ;;
    --version|--tag)
      VERSION="$2"
      shift 2
      ;;
    --current-version)
      CURRENT_VERSION="$2"
      shift 2
      ;;
    --keep)
      KEEP="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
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
  TAG="$CURRENT_VERSION"
fi

if [ -z "$TAG" ]; then
  echo "Image version is required. Pass --version <version>, --current-version <version>, or set IMAGE_TAG." >&2
  exit 1
fi

if ! [[ "$KEEP" =~ ^[0-9]+$ ]]; then
  echo "--keep must be a non-negative integer." >&2
  exit 1
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "GitHub CLI (gh) is required." >&2
  exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "jq is required." >&2
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "GitHub CLI is not authenticated. Run: gh auth login --scopes write:packages,delete:packages,read:packages" >&2
  exit 1
fi

if ! gh auth status 2>&1 | grep -Eq 'write:packages|delete:packages|read:packages'; then
  echo "GitHub CLI token appears to be missing package scopes. Ensure it includes package access scopes such as write:packages or delete:packages." >&2
  exit 1
fi

detect_package_base() {
  local owner="$1"
  local package="$2"
  local enc
  enc="${package//\//%2F}"
  if gh api "/users/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    printf '/users/%s/packages/container/%s/versions\n' "$owner" "$enc"
    return 0
  fi
  if gh api "/orgs/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    printf '/orgs/%s/packages/container/%s/versions\n' "$owner" "$enc"
    return 0
  fi
  return 1
}

prune_package_versions() {
  local owner="$1"
  local package="$2"
  local tag="$3"
  local keep_count="$4"
  local base
  if ! base="$(detect_package_base "$owner" "$package")"; then
    echo "Skip ${package}: package not found under owner ${owner}."
    return 0
  fi

  local payload
  payload="$(gh api "${base}?per_page=100")"

  local matches
  matches="$(
    printf '%s\n' "$payload" | jq -c --arg TAG "$tag" '
      map(select(.metadata.container.tags[]? == $TAG))
      | sort_by(.created_at)
      | reverse
      | .[]
      | {
          id,
          created_at,
          updated_at,
          tags: (.metadata.container.tags // [])
        }
    '
  )"

  if [ -z "$matches" ]; then
    echo "No package versions found for ${package}:${tag}"
    return 0
  fi

  local total
  total="$(printf '%s\n' "$matches" | jq -s 'length')"
  echo "Found ${total} matching package version(s) for ${package}:${tag}"

  local victims
  victims="$(
    printf '%s\n' "$matches" | jq -sc --argjson KEEP "$keep_count" '
      if $KEEP <= 0 then .
      else .[$KEEP:]
      end
      | .[]
    '
  )"

  if [ -z "$victims" ]; then
    echo "Nothing to delete for ${package}:${tag}; newest ${keep_count} version(s) already retained."
    return 0
  fi

  while IFS= read -r row; do
    [ -z "$row" ] && continue
    local version_id created_at tags
    version_id="$(printf '%s\n' "$row" | jq -r '.id')"
    created_at="$(printf '%s\n' "$row" | jq -r '.created_at')"
    tags="$(printf '%s\n' "$row" | jq -r '.tags | join(",")')"
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] delete ${package} version_id=${version_id} created_at=${created_at} tags=${tags}"
      continue
    fi
    echo "Deleting ${package} version_id=${version_id} created_at=${created_at} tags=${tags}"
    gh api -X DELETE "${base}/${version_id}" >/dev/null
  done <<<"$victims"
}

services=(
  "backend"
  "broker-runner-service"
  "account-service"
  "orders-service"
  "market-data-service"
  "risk-service"
  "sim-service"
  "strategy-spec-service"
  "strategy-service"
  "frontend"
)

echo "Pruning public GHCR image duplicates for tag: ${TAG}"
echo "Owner: ${OWNER}"
echo "Keep newest package versions per image: ${KEEP}"
if [ "$DRY_RUN" -eq 1 ]; then
  echo "Dry-run mode enabled; nothing will be deleted."
fi

for image in "${services[@]}"; do
  prune_package_versions "$OWNER" "algo-trader/${image}" "$TAG" "$KEEP"
done

echo "Prune complete."
