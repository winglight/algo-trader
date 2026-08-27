#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WORKSPACE_DIR="$(cd "${PROJECT_ROOT}/.." && pwd)"
SDK_DIR="${ATI_SHARED_SDK_DIR:-${WORKSPACE_DIR}/ati-shared-sdk}"
PUBLIC_SOURCE_DIR="${ATI_PUBLIC_SOURCE_DIR:-${WORKSPACE_DIR}/algo-trader-ib}"
BUILD_SCRIPT="${PROJECT_ROOT}/scripts/deploy/build_and_push_public_images.sh"
LOG_CLEANUP_SCRIPT="${PROJECT_ROOT}/scripts/maintenance/cleanup_old_logs.sh"
VERSION_FILE="${ATI_PUBLIC_VERSION_FILE:-${WORKSPACE_DIR}/.public-image-current-version}"
STATUS_FILE="${ATI_PUBLIC_RELEASE_STATUS_FILE:-${WORKSPACE_DIR}/.weekly-public-release-status}"
PUBLIC_INSTALL_DIR="${ATI_PUBLIC_INSTALL_DIR:-${HOME}/ati-local-runtime}"
LOCK_FILE="${ATI_PUBLIC_RELEASE_LOCK_FILE:-${WORKSPACE_DIR}/.weekly-public-release.lock}"
OWNER="${ATI_PUBLIC_IMAGE_OWNER:-winglight}"

# cron commonly supplies a very small PATH.
export PATH="${ATI_CRON_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin}:${PATH:-}"

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/weekly_public_release.sh
  scripts/deploy/weekly_public_release.sh --install-cron
  scripts/deploy/weekly_public_release.sh --show-next-version

The release job updates the Algo Trader and ATI Shared SDK main branches with
ff-only pulls, publishes the next public image version, validates application
imports, updates every VPS application container to the immutable release tag,
and requires full image and health checks before pruning rollback images.
EOF
}

bump_version() {
  local version="$1" major minor patch
  if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Invalid version in ${VERSION_FILE}: ${version}" >&2
    return 1
  fi
  IFS='.' read -r major minor patch <<<"$version"
  major=$((10#$major)); minor=$((10#$minor)); patch=$((10#$patch))
  if [ "$patch" -lt 99 ]; then patch=$((patch + 1)); else minor=$((minor + 1)); patch=0; fi
  printf '%s.%s.%s\n' "$major" "$minor" "$patch"
}

read_current_version() {
  local version
  [ -f "$VERSION_FILE" ] || { echo "Version file not found: ${VERSION_FILE}" >&2; return 1; }
  version="$(tr -d '[:space:]' <"$VERSION_FILE")"
  bump_version "$version" >/dev/null
  printf '%s\n' "$version"
}

install_cron() {
  local marker="# ati-weekly-public-release" cron_line current_crontab
  command -v crontab >/dev/null 2>&1 || { echo "crontab is required." >&2; return 1; }
  cron_line="0 6 * * 6 cd ${WORKSPACE_DIR} && ${SCRIPT_DIR}/weekly_public_release.sh 2>&1 | logger -t ati-weekly-public-release ${marker}"
  current_crontab="$(crontab -l 2>/dev/null || true)"
  {
    printf '%s\n' "$current_crontab" | awk -v marker="$marker" 'index($0, marker) == 0'
    printf '%s\n' "$cron_line"
  } | crontab -
  echo "Installed cron schedule: every Saturday at 06:00 (VPS system timezone)."
}

case "${1:-}" in
  "") ;;
  --install-cron) install_cron; exit 0 ;;
  --show-next-version) bump_version "$(read_current_version)"; exit 0 ;;
  --help|-h) usage; exit 0 ;;
  *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
esac

for command_name in bash docker flock git; do
  command -v "$command_name" >/dev/null 2>&1 || { echo "Required command not found: ${command_name}" >&2; exit 1; }
done
[ -x "$BUILD_SCRIPT" ] || { echo "Build script is missing: ${BUILD_SCRIPT}" >&2; exit 1; }
[ -x "${PUBLIC_SOURCE_DIR}/scripts/install.sh" ] || { echo "Public installer source not found: ${PUBLIC_SOURCE_DIR}" >&2; exit 1; }
[ -d "${PUBLIC_INSTALL_DIR}" ] || { echo "Public installation not found: ${PUBLIC_INSTALL_DIR}" >&2; exit 1; }
[ -d "${SDK_DIR}/.git" ] || { echo "ATI Shared SDK repository not found: ${SDK_DIR}" >&2; exit 1; }

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "Another public release job is already running; skipping."
  exit 0
fi

release_result="failed"
release_version="unknown"
write_status() {
  local rc=$? status_tmp
  set +e
  [ "$rc" -eq 0 ] && release_result="success"
  status_tmp="$(mktemp "${STATUS_FILE}.tmp.XXXXXX")"
  printf 'status=%s\nversion=%s\nfinished_at=%s\n' \
    "$release_result" "$release_version" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$status_tmp"
  mv "$status_tmp" "$STATUS_FILE"
}
trap write_status EXIT

sync_repository() {
  local repo="$1" label="$2" branch
  branch="$(git -C "$repo" branch --show-current)"
  [ "$branch" = "main" ] || { echo "${label} must be on main, found: ${branch}" >&2; return 1; }
  git -C "$repo" diff --quiet --ignore-submodules=dirty || { echo "${label} has tracked changes; refusing release." >&2; return 1; }
  git -C "$repo" diff --cached --quiet --ignore-submodules=dirty || { echo "${label} has staged changes; refusing release." >&2; return 1; }
  git -C "$repo" pull --ff-only origin main
  echo "${label} source: $(git -C "$repo" rev-parse HEAD)"
}

sync_project_submodules() {
  # A clean but out-of-sync submodule previously caused the public frontend to
  # be built from a commit other than the one pinned by the main repository.
  git -C "$PROJECT_ROOT" submodule foreach --quiet --recursive \
    'git diff --quiet && git diff --cached --quiet' || {
      echo "A project submodule has tracked changes; refusing release." >&2
      return 1
    }
  git -C "$PROJECT_ROOT" submodule update --init --recursive --checkout
  if git -C "$PROJECT_ROOT" submodule status --recursive | grep -Eq '^[-+U]'; then
    echo "A project submodule is not at its pinned commit; refusing release." >&2
    return 1
  fi
  git -C "$PROJECT_ROOT" submodule status --recursive
}

validate_image_import() {
  local image="$1" statement="$2"
  echo "Validating image import: ${image}"
  docker run --rm --pull always --entrypoint python "$image" -c "$statement"
}

wait_for_service() {
  local container="$1" port="$2" health_path="${3:-/healthz}" attempts=60 state
  while [ "$attempts" -gt 0 ]; do
    state="$(docker inspect --format '{{.State.Status}}|{{.RestartCount}}' "$container" 2>/dev/null || true)"
    if [ "$state" = "running|0" ] && docker exec "$container" python -c \
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${port}${health_path}', timeout=5).read()" \
      >/dev/null 2>&1; then
      echo "Healthy: ${container}"
      return 0
    fi
    sleep 2
    attempts=$((attempts - 1))
  done
  echo "Health check failed: ${container} (${state:-missing})" >&2
  docker logs --tail 120 "$container" >&2 || true
  return 1
}

validate_running_version() {
  local expected="$1"
  docker exec algo-trader-backend python -c \
    "import json, urllib.request; actual = json.load(urllib.request.urlopen('http://127.0.0.1:8000/system/info', timeout=5)).get('version'); assert actual == '${expected}', f'expected ${expected}, got {actual}'"
  echo "Running backend version: ${expected}"
}

APPLICATION_SERVICES=(
  backend
  broker-runner-service
  account-service
  orders-service
  market-data-service
  risk-service
  simulation-service
  strategy-spec-service
  strategy-service
  screeners-service
  service-watchdog
  frontend
)
declare -A SERVICE_CONTAINERS=(
  [backend]=algo-trader-backend
  [broker-runner-service]=algo-trader-broker-runner
  [account-service]=algo-trader-account
  [orders-service]=algo-trader-orders
  [market-data-service]=algo-trader-market-data
  [risk-service]=algo-trader-risk
  [simulation-service]=algo-trader-sim
  [strategy-spec-service]=algo-trader-strategy-spec
  [strategy-service]=algo-trader-strategy
  [screeners-service]=algo-trader-screeners
  [service-watchdog]=algo-trader-service-watchdog
  [frontend]=algo-trader-frontend
)
declare -A SERVICE_PACKAGES=(
  [backend]=backend
  [broker-runner-service]=broker-runner-service
  [account-service]=account-service
  [orders-service]=orders-service
  [market-data-service]=market-data-service
  [risk-service]=risk-service
  [simulation-service]=sim-service
  [strategy-spec-service]=strategy-spec-service
  [strategy-service]=strategy-service
  [screeners-service]=screeners-service
  [service-watchdog]=backend
  [frontend]=frontend
)
declare -A SERVICE_PORTS=(
  [backend]=8000
  [broker-runner-service]=8115
  [account-service]=8100
  [orders-service]=8101
  [market-data-service]=8102
  [risk-service]=8103
  [simulation-service]=8111
  [strategy-spec-service]=8114
  [strategy-service]=8104
  [screeners-service]=8116
  [service-watchdog]=8110
)
declare -A SERVICE_HEALTH_PATHS=(
  [service-watchdog]=/watchdog/collect/healthz
)
declare -A previous_image_ids=()
previous_app_version="0.1.0"

set_runtime_env_value() {
  local key="$1" value="$2" env_file="${PUBLIC_INSTALL_DIR}/.env" tmp
  [ -f "$env_file" ] || { echo "Runtime environment not found: ${env_file}" >&2; return 1; }
  tmp="$(mktemp "${env_file}.tmp.XXXXXX")"
  awk -v key="$key" -v value="$value" '
    BEGIN { replaced = 0 }
    $0 ~ "^[[:space:]]*" key "=" {
      if (!replaced) print key "=" value
      replaced = 1
      next
    }
    { print }
    END { if (!replaced) print key "=" value }
  ' "$env_file" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$env_file"
}

pin_runtime_release() {
  local tag="$1" app_version="${2:-$1}"
  set_runtime_env_value ATI_IMAGE_TAG "$tag"
  set_runtime_env_value BROKER_RUNNER_IMAGE "ghcr.io/${OWNER}/algo-trader/broker-runner-service:${tag}"
  set_runtime_env_value FRONTEND_IMAGE "ghcr.io/${OWNER}/algo-trader/frontend:${tag}"
  set_runtime_env_value APP_VERSION "$app_version"
}

capture_running_images() {
  local service container detected_version
  for service in "${APPLICATION_SERVICES[@]}"; do
    container="${SERVICE_CONTAINERS[$service]}"
    previous_image_ids[$service]="$(docker inspect --format '{{.Image}}' "$container" 2>/dev/null || true)"
  done
  detected_version="$(docker exec algo-trader-backend python -c \
    "import json, urllib.request; print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/system/info', timeout=5)).get('version', ''))" \
    2>/dev/null || true)"
  if [ -n "$detected_version" ]; then
    previous_app_version="$detected_version"
  fi
}

expected_service_image() {
  local service="$1" tag="$2"
  printf 'ghcr.io/%s/algo-trader/%s:%s\n' "$OWNER" "${SERVICE_PACKAGES[$service]}" "$tag"
}

validate_running_images() {
  local tag="$1" service container expected actual failed=0
  for service in "${APPLICATION_SERVICES[@]}"; do
    container="${SERVICE_CONTAINERS[$service]}"
    expected="$(expected_service_image "$service" "$tag")"
    actual="$(docker inspect --format '{{.Config.Image}}' "$container" 2>/dev/null || true)"
    if [ "$actual" != "$expected" ]; then
      echo "Image mismatch: ${container}; expected ${expected}, got ${actual:-missing}" >&2
      failed=1
    else
      echo "Running image: ${container} -> ${expected}"
    fi
  done
  [ "$failed" -eq 0 ]
}

wait_for_frontend() {
  local attempts=60 state
  while [ "$attempts" -gt 0 ]; do
    state="$(docker inspect --format '{{.State.Status}}|{{.RestartCount}}' algo-trader-frontend 2>/dev/null || true)"
    if [ "$state" = "running|0" ] && docker exec algo-trader-frontend \
      wget -qO- http://127.0.0.1/healthz >/dev/null 2>&1; then
      echo "Healthy: algo-trader-frontend"
      return 0
    fi
    sleep 2
    attempts=$((attempts - 1))
  done
  echo "Health check failed: algo-trader-frontend (${state:-missing})" >&2
  docker logs --tail 120 algo-trader-frontend >&2 || true
  return 1
}

validate_all_services() {
  local tag="$1" service
  validate_running_images "$tag" || return 1
  for service in "${!SERVICE_PORTS[@]}"; do
    wait_for_service \
      "${SERVICE_CONTAINERS[$service]}" \
      "${SERVICE_PORTS[$service]}" \
      "${SERVICE_HEALTH_PATHS[$service]:-/healthz}" || return 1
  done
  wait_for_frontend || return 1
  validate_running_version "$tag"
}

normalize_log_directory_permissions() {
  local log_dir="$1" owner_id group_id blocked_dir
  blocked_dir="$(find "$log_dir" -xdev -type d ! -writable -print -quit)"
  [ -n "$blocked_dir" ] || return 0

  # Log files are written by root-running containers, but rotation is executed
  # by the ubuntu cron user. Unlink permission belongs to the parent directory,
  # so normalize directories only; do not rewrite or chown log files.
  case "$log_dir" in
    "${WORKSPACE_DIR}"/*/logs|"${SDK_DIR}"/src/logs) ;;
    *) echo "Refusing privileged permission repair outside workspace log directories: ${log_dir}" >&2; return 1 ;;
  esac
  command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null || {
    echo "Cannot repair log directory permissions without passwordless sudo: ${blocked_dir}" >&2
    return 1
  }
  owner_id="$(id -u)"
  group_id="$(id -g)"
  echo "Normalizing log directory ownership for cron cleanup: ${log_dir}"
  sudo -n find "$log_dir" -xdev -type d -exec chown "${owner_id}:${group_id}" {} +
  sudo -n find "$log_dir" -xdev -type d -exec chmod u+rwx {} +
}

rollback_application_services() {
  local rollback_tag="rollback-${release_version//./-}-$(date +%s)" service image_id package
  echo "Rolling back every application service to its pre-update image..." >&2
  for service in "${APPLICATION_SERVICES[@]}"; do
    image_id="${previous_image_ids[$service]:-}"
    package="${SERVICE_PACKAGES[$service]}"
    [ -n "$image_id" ] || continue
    docker tag "$image_id" "ghcr.io/${OWNER}/algo-trader/${package}:${rollback_tag}"
  done
  pin_runtime_release "$rollback_tag" "$previous_app_version"
  docker compose -f "${PUBLIC_INSTALL_DIR}/docker-compose.yml" up -d \
    --force-recreate --pull never "${APPLICATION_SERVICES[@]}"
  validate_running_images "$rollback_tag" || true
}

echo "Synchronizing release source repositories..."
sync_repository "$PROJECT_ROOT" "Algo Trader"
sync_project_submodules
sync_repository "$SDK_DIR" "ATI Shared SDK"
sync_repository "$PUBLIC_SOURCE_DIR" "Algo Trader public installer"

current_version="$(read_current_version)"
next_version="$(bump_version "$current_version")"
release_version="$next_version"
echo "Publishing public images: ${current_version} -> ${next_version}"
capture_running_images

"$BUILD_SCRIPT" --owner "$OWNER" --version "$next_version"

# Import the exact immutable tag before it is allowed to replace the runtime.
# These checks catch missing COPY directives and mismatched Shared SDK builds.
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/backend:${next_version}" \
  "from src.server.application import create_app; from src.server.config import load_app_settings; assert callable(create_app); assert load_app_settings().version == '${next_version}'"
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/strategy-spec-service:${next_version}" \
  "from src.strategy_spec_service.application import create_app; assert callable(create_app)"

echo "Updating the existing public installation non-interactively..."
if ! ATI_ALLOW_UPDATE=1 ATI_UPDATE_IMAGE_TAG="$next_version" \
  ATI_INSTALL_DIR="$PUBLIC_INSTALL_DIR" \
  bash "${PUBLIC_SOURCE_DIR}/scripts/install.sh" --non-interactive --update; then
  rollback_application_services
  exit 1
fi

pin_runtime_release "$next_version"
docker compose -f "${PUBLIC_INSTALL_DIR}/docker-compose.yml" pull "${APPLICATION_SERVICES[@]}"
docker compose -f "${PUBLIC_INSTALL_DIR}/docker-compose.yml" up -d \
  --force-recreate --pull never "${APPLICATION_SERVICES[@]}"

if ! validate_all_services "$next_version"; then
  rollback_application_services
  exit 1
fi

version_tmp="$(mktemp "${VERSION_FILE}.tmp.XXXXXX")"
printf '%s\n' "$next_version" >"$version_tmp"
mv "$version_tmp" "$VERSION_FILE"
echo "Recorded validated running version: ${next_version}"

echo "Removing Docker images and build cache not used by containers..."
docker image prune --all --force
docker builder prune --all --force

echo "Removing rotated logs older than today..."
log_dirs=(
  "${PROJECT_ROOT}/logs"
  "${WORKSPACE_DIR}/algo-trader-ib/logs"
  "${SDK_DIR}/src/logs"
  "${WORKSPACE_DIR}/cloud/logs"
)
for log_dir in "${log_dirs[@]}"; do
  if [ -d "$log_dir" ]; then
    if ! normalize_log_directory_permissions "$log_dir"; then
      echo "WARNING: could not normalize permissions for ${log_dir}; release remains healthy." >&2
    elif ! bash "$LOG_CLEANUP_SCRIPT" "$log_dir"; then
      echo "WARNING: could not remove one or more rotated logs from ${log_dir}; release remains healthy." >&2
    fi
  fi
done

echo "Weekly public release completed: ${next_version}"
