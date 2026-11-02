#!/usr/bin/env bash
set -euo pipefail

# This script removes log files that do not correspond to the current date.
# It keeps undated log files (e.g., service.log) and the dated log file for today.

# Resolve repository root based on the script's location.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

LOGS_DIR="${1:-$REPO_ROOT/logs}"

if [[ ! -d "$LOGS_DIR" ]]; then
  echo "Logs directory not found: $LOGS_DIR" >&2
  exit 1
fi

TODAY="$(date +%Y-%m-%d)"

# Remove dated log files that do not match today's date.
find "$LOGS_DIR" -type f -name '*.log.*' ! -name "*.log.$TODAY" -print -delete
