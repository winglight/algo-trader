#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$PROJECT_ROOT"

USERNAME=""
TAG=""
PACKAGES=""
ALL=false
DRY_RUN=false
YES=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    -u|--username)
      USERNAME="$2"
      shift 2
      ;;
    -t|--tag)
      TAG="$2"
      shift 2
      ;;
    --packages)
      PACKAGES="$2"
      shift 2
      ;;
    --all)
      ALL=true
      shift 1
      ;;
    --dry-run)
      DRY_RUN=true
      shift 1
      ;;
    -y|--yes)
      YES=true
      shift 1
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

if [[ -z "$USERNAME" || -z "$TAG" ]]; then
  echo "Missing --username or --tag" >&2
  exit 1
fi

if [[ "$ALL" == true && -n "$PACKAGES" ]]; then
  echo "--all conflicts with --packages" >&2
  exit 1
fi

default_services=(
  backend
  account-service
  orders-service
  market-data-service
  risk-service
  strategy-service
  frontend
)

declare -a pkgs
if [[ "$ALL" == true ]]; then
  for svc in "${default_services[@]}"; do pkgs+=("algo-trader/${svc}"); done
elif [[ -n "$PACKAGES" ]]; then
  IFS=',' read -r -a arr <<<"$PACKAGES"
  for p in "${arr[@]}"; do pkgs+=("$p"); done
else
  echo "Specify --packages or --all" >&2
  exit 1
fi

determine_base() {
  local owner="$1" package="$2"
  local enc="${package//\//%2F}"
  if gh api "/users/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    echo "/users/${owner}/packages/container/${enc}/versions"
    return 0
  fi
  if gh api "/orgs/${owner}/packages/container/${enc}" >/dev/null 2>&1; then
    echo "/orgs/${owner}/packages/container/${enc}/versions"
    return 0
  fi
  echo ""
  return 1
}

delete_for_package() {
  local owner="$1" package="$2" tag="$3"
  local base; base="$(determine_base "$owner" "$package")" || return 0
  local page=1
  local found=0
  while :; do
    local out
    out="$(gh api "${base}?per_page=100&page=${page}" 2>/dev/null || echo "[]")"
    if [[ "$out" == "[]" ]]; then
      break
    fi
    local ids
    ids=$(printf "%s" "$out" | jq -r --arg TAG "$tag" '.[] | select(.metadata.container.tags[]? == $TAG) | .id' 2>/dev/null || true)
    if [[ -n "$ids" ]]; then
      found=1
      if [[ "$DRY_RUN" == true ]]; then
        while IFS= read -r vid; do [[ -z "$vid" ]] && continue; echo "${package} ${tag} ${vid}"; done <<<"$ids"
      else
        while IFS= read -r vid; do [[ -z "$vid" ]] && continue; gh api -X DELETE "${base}/${vid}" >/dev/null 2>&1 || true; done <<<"$ids"
      fi
    fi
    page=$((page+1))
  done
  if [[ "$found" -eq 0 ]]; then
    echo "${package} ${tag} none"
  fi
}

if ! command -v gh >/dev/null 2>&1; then echo "Missing gh" >&2; exit 1; fi
if ! command -v jq >/dev/null 2>&1; then echo "Missing jq" >&2; exit 1; fi

if [[ "$YES" != true ]]; then
  echo "Delete all versions of tag ${TAG} under ${USERNAME}: ${pkgs[*]}? [y/N]"
  read -r ans
  if [[ "${ans:-N}" != "y" && "${ans:-N}" != "Y" ]]; then exit 1; fi
fi

for package in "${pkgs[@]}"; do
  delete_for_package "$USERNAME" "$package" "$TAG"
done

