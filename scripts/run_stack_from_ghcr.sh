#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$PROJECT_ROOT"

USERNAME="${GHCR_USERNAME:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --username)
      USERNAME="$2"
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
  echo "Missing --username or GHCR_USERNAME" >&2
  exit 1
fi

export GHCR_USERNAME="$USERNAME"

if ! docker network inspect stack >/dev/null 2>&1; then
  docker network create --subnet 172.20.0.0/16 stack >/dev/null 2>&1 || true
fi

docker compose -f docker/docker-compose.ghcr.yml pull
docker compose -f docker/docker-compose.ghcr.yml up -d

echo "ok"