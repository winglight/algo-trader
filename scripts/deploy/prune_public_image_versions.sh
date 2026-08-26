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
KEEP_UNTAGGED=1

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/prune_public_image_versions.sh [options]

Options:
  --owner <name>           GHCR owner or org. Default: $GHCR_USERNAME or winglight.
  --version <version>      Only prune duplicates for this image version tag.
  --current-version <v>    Alias for --version.
  --tag <tag>              Alias for --version.
  --keep <count>           Keep newest N package versions per tag. Default: 1.
  --keep-untagged          Keep untagged versions (the safe default). Multi-arch
                           child manifests are exposed as untagged versions.
  --delete-unreferenced-untagged
                           Delete untagged versions not referenced by retained
                           indexes. Use only when registry inspection is known
                           to work for every package.
  --dry-run                Print matching versions without deleting them.
  --help, -h               Show this help.

This script targets the same public GHCR packages published by
scripts/deploy/build_and_push_public_images.sh and deletes older duplicate
package versions. By default it scans all tags and keeps only the newest N
package versions per tag.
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
    --keep-untagged)
      KEEP_UNTAGGED=1
      shift
      ;;
    --delete-unreferenced-untagged)
      KEEP_UNTAGGED=0
      shift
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

if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required." >&2
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "GitHub CLI is not authenticated. Run: gh auth login --scopes write:packages,delete:packages,read:packages" >&2
  exit 1
fi

AUTH_STATUS="$(gh auth status 2>&1 || true)"
if ! printf '%s\n' "$AUTH_STATUS" | grep -Eq 'read:packages|write:packages|delete:packages'; then
  echo "GitHub CLI token is missing package read access." >&2
  echo "Current GitHub CLI auth status:" >&2
  printf '%s\n' "$AUTH_STATUS" >&2
  echo "Run: gh auth refresh -h github.com -s write:packages" >&2
  exit 1
fi
if [ "$DRY_RUN" -eq 0 ] && ! printf '%s\n' "$AUTH_STATUS" | grep -q 'delete:packages'; then
  echo "GitHub CLI token is missing delete:packages." >&2
  echo "Current GitHub CLI auth status:" >&2
  printf '%s\n' "$AUTH_STATUS" >&2
  echo "Run: gh auth refresh -h github.com -s delete:packages" >&2
  exit 1
fi

detect_package_base() {
  local owner="$1"
  local package="$2"
  local enc
  enc="${package//\//%2F}"
  if gh api "/users/${owner}/packages/container/${enc}/versions?per_page=1" >/dev/null 2>&1; then
    printf '/users/%s/packages/container/%s/versions\n' "$owner" "$enc"
    return 0
  fi
  if gh api "/orgs/${owner}/packages/container/${enc}/versions?per_page=1" >/dev/null 2>&1; then
    printf '/orgs/%s/packages/container/%s/versions\n' "$owner" "$enc"
    return 0
  fi
  return 1
}

registry_token() {
  local owner="$1"
  local package="$2"
  curl -fsSL "https://ghcr.io/token?service=ghcr.io&scope=repository:${owner}/${package}:pull" | jq -r '.token'
}

registry_manifest() {
  local owner="$1"
  local package="$2"
  local reference="$3"
  local token="$4"
  curl -fsSL \
    -H "Authorization: Bearer ${token}" \
    -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json" \
    "https://ghcr.io/v2/${owner}/${package}/manifests/${reference}"
}

collect_referenced_digests() {
  local owner="$1"
  local package="$2"
  local versions="$3"
  local keep_ids="$4"
  local token
  token="$(registry_token "$owner" "$package")"

  printf '%s\n' "$versions" | jq -r --arg KEEP_IDS "$(printf '%s\n' "$keep_ids" | paste -sd, -)" '
    ($KEEP_IDS | split(",") | map(select(length > 0))) as $keep_ids
    | .[]
    | select((.id | tostring) as $id | ($keep_ids | index($id)))
    | .name
  ' | while IFS= read -r digest; do
    [ -z "$digest" ] && continue
    printf '%s\n' "$digest"
    local manifest
    if ! manifest="$(registry_manifest "$owner" "$package" "$digest" "$token" 2>/dev/null)"; then
      echo "Warning: unable to inspect retained manifest ${package}@${digest}; keeping digest only." >&2
      continue
    fi
    printf '%s\n' "$manifest" | jq -r '.manifests[]?.digest'
  done | sort -u
}

prune_package_versions() {
  local owner="$1"
  local package="$2"
  local tag_filter="${3:-}"
  local keep_count="$4"
  local keep_untagged="$5"
  local base
  if ! base="$(detect_package_base "$owner" "$package")"; then
    echo "Skip ${package}: package not found under owner ${owner}."
    return 0
  fi

  local payload
  payload="$(gh api --paginate "${base}?per_page=100" | jq -s 'add')"

  local versions
  versions="$(
    printf '%s\n' "$payload" | jq -c '
      map({
        id,
        name,
        created_at,
        updated_at,
        tags: (.metadata.container.tags // [])
      })
    '
  )"

  if [ "$(printf '%s\n' "$versions" | jq 'length')" -eq 0 ]; then
    echo "No package versions found for ${package}"
    return 0
  fi

  local keep_ids
  if [ -n "$tag_filter" ]; then
    keep_ids="$(
      printf '%s\n' "$versions" | jq -r --arg TAG "$tag_filter" --argjson KEEP "$keep_count" '
        [ .[]
          | select(.tags[]? == $TAG)
        ]
        | sort_by(.created_at)
        | reverse
        | if $KEEP <= 0 then [] else .[:$KEEP] end
        | .[]?.id
      ' | sort -u
    )"

    local total untagged_total
    total="$(
      printf '%s\n' "$versions" | jq -r --arg TAG "$tag_filter" '
        [ .[]
          | select(.tags[]? == $TAG)
        ] | length
      '
    )"
    untagged_total="$(printf '%s\n' "$versions" | jq -r '[ .[] | select((.tags | length) == 0) ] | length')"

    if [ "$total" -eq 0 ]; then
      if [ "$untagged_total" -eq 0 ]; then
        echo "No package versions found for ${package}:${tag_filter}"
        return 0
      fi
      echo "Found 0 tagged and ${untagged_total} untagged package version(s) for ${package}:${tag_filter}"
    else
      echo "Found ${total} matching tagged and ${untagged_total} untagged package version(s) for ${package}:${tag_filter}"
    fi

    if [ "$total" -eq 0 ]; then
      return 0
    fi
  else
    keep_ids="$(
      printf '%s\n' "$versions" | jq -r --argjson KEEP "$keep_count" '
        . as $versions
        | [ $versions[].tags[]? ]
        | unique[]
        | . as $tag
        | [ $versions[] | select(.tags[]? == $tag) ]
        | sort_by(.created_at)
        | reverse
        | if $KEEP <= 0 then [] else .[:$KEEP] end
        | .[]?.id
      ' | sort -u
    )"

    local total tagged_total untagged_total
    total="$(printf '%s\n' "$versions" | jq 'length')"
    tagged_total="$(printf '%s\n' "$versions" | jq -r '[ .[] | select((.tags | length) > 0) ] | length')"
    untagged_total="$(printf '%s\n' "$versions" | jq -r '[ .[] | select((.tags | length) == 0) ] | length')"
    echo "Found ${total} package version(s) for ${package} (${tagged_total} tagged, ${untagged_total} untagged)"
  fi

  local protected_digests
  protected_digests="$(collect_referenced_digests "$owner" "$package" "$versions" "$keep_ids")"

  local victims
  victims="$(
    if [ -n "$tag_filter" ]; then
      printf '%s\n' "$versions" | jq -c --arg TAG "$tag_filter" --arg KEEP_IDS "$(printf '%s\n' "$keep_ids" | paste -sd, -)" --arg PROTECTED_DIGESTS "$protected_digests" --argjson KEEP_UNTAGGED "$keep_untagged" '
        ($KEEP_IDS | split(",") | map(select(length > 0))) as $keep_ids
        | ($PROTECTED_DIGESTS | split("\n") | map(select(length > 0))) as $protected_digests
        | .[]
        | select(
            (((.tags | length) == 0) and ($KEEP_UNTAGGED == 0) and ((.name as $name | $protected_digests | index($name)) | not))
            or (
              (.tags[]? == $TAG)
              and ((.id | tostring) as $id | ($keep_ids | index($id)) | not)
            )
          )
      '
    else
      printf '%s\n' "$versions" | jq -c --arg KEEP_IDS "$(printf '%s\n' "$keep_ids" | paste -sd, -)" --arg PROTECTED_DIGESTS "$protected_digests" --argjson KEEP_UNTAGGED "$keep_untagged" '
        ($KEEP_IDS | split(",") | map(select(length > 0))) as $keep_ids
        | ($PROTECTED_DIGESTS | split("\n") | map(select(length > 0))) as $protected_digests
        | .[]
        | select(
            (((.tags | length) == 0) and ($KEEP_UNTAGGED == 0) and ((.name as $name | $protected_digests | index($name)) | not))
            or ((.id | tostring) as $id | ($keep_ids | index($id)) | not)
          )
      '
    fi
  )"

  if [ -z "$victims" ]; then
    if [ -n "$tag_filter" ]; then
      echo "Nothing to delete for ${package}:${tag_filter}; newest ${keep_count} version(s) already retained."
    else
      echo "Nothing to delete for ${package}; newest ${keep_count} version(s) per tag already retained."
    fi
    return 0
  fi

  while IFS= read -r row; do
    [ -z "$row" ] && continue
    local version_id created_at tags name
    version_id="$(printf '%s\n' "$row" | jq -r '.id')"
    created_at="$(printf '%s\n' "$row" | jq -r '.created_at')"
    name="$(printf '%s\n' "$row" | jq -r '.name')"
    tags="$(printf '%s\n' "$row" | jq -r '.tags | join(",")')"
    if [ -z "$tags" ]; then
      tags="<untagged>"
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] delete ${package} version_id=${version_id} created_at=${created_at} name=${name} tags=${tags}"
      continue
    fi
    echo "Deleting ${package} version_id=${version_id} created_at=${created_at} name=${name} tags=${tags}"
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
  "screeners-service"
  "frontend"
)

if [ -n "$TAG" ]; then
  echo "Pruning public GHCR image duplicates for tag: ${TAG}"
else
  echo "Pruning public GHCR image duplicates for all tags"
fi
echo "Owner: ${OWNER}"
echo "Keep newest package versions per image: ${KEEP}"
if [ "$DRY_RUN" -eq 1 ]; then
  echo "Dry-run mode enabled; nothing will be deleted."
fi
if [ "$KEEP_UNTAGGED" -eq 1 ]; then
  echo "Untagged package versions will be kept."
else
  echo "Unreferenced untagged package versions will be deleted."
fi

for image in "${services[@]}"; do
  prune_package_versions "$OWNER" "algo-trader/${image}" "$TAG" "$KEEP" "$KEEP_UNTAGGED"
done

echo "Prune complete."
