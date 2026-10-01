#!/usr/bin/env bash
# Source this file; retry only individual network/build commands, never a
# function containing configuration changes or health checks (Bash suppresses
# errexit inside a command tested by `if`).
retry_network() {
  local label="$1" attempt=1 rc delay="${ATI_RELEASE_RETRY_DELAY_SECONDS:-10}"
  local attempts="${ATI_RELEASE_RETRY_ATTEMPTS:-4}"
  shift
  if ! [[ "$attempts" =~ ^[1-9][0-9]*$ && "$delay" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "Invalid release retry settings: attempts must be positive; delay must be non-negative." >&2
    return 2
  fi
  while true; do
    echo "${label}: attempt ${attempt}/${attempts}"
    if "$@"; then
      return 0
    else
      rc=$?
    fi
    if [ "$attempt" -ge "$attempts" ]; then
      echo "${label}: exhausted ${attempts} attempts (exit ${rc})." >&2
      return "$rc"
    fi
    echo "${label}: failed (exit ${rc}); retrying in ${delay}s." >&2
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
    [ "$delay" -le 120 ] || delay=120
  done
}
