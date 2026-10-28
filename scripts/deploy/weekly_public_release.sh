#!/usr/bin/env bash
set -euo pipefail
set -E
IFS=$'\n\t'

RED=$'\033[31m'
RESET=$'\033[0m'

print_error() {
  printf '%sERROR: %s%s\n' "$RED" "$*" "$RESET" >&2
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}")"
source "${SCRIPT_DIR}/retry_network.sh"
source "${SCRIPT_DIR}/native_build_platform.sh"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WORKSPACE_DIR="$(cd "${PROJECT_ROOT}/.." && pwd)"
SDK_DIR="${ATI_SHARED_SDK_DIR:-${WORKSPACE_DIR}/ati-shared-sdk}"
PUBLIC_SOURCE_DIR="${ATI_PUBLIC_SOURCE_DIR:-${WORKSPACE_DIR}/algo-trader-ib}"
ORCHESTRATOR_DIR="${ATI_WORKER_ORCHESTRATOR_DIR:-${WORKSPACE_DIR}/ati-worker-orchestrator}"
CLOUD_DIR="${ATI_CLOUD_SOURCE_DIR:-${WORKSPACE_DIR}/cloud}"
BUILD_SCRIPT="${PROJECT_ROOT}/scripts/deploy/build_and_push_public_images.sh"
LOG_CLEANUP_SCRIPT="${PROJECT_ROOT}/scripts/maintenance/cleanup_old_logs.sh"
VERSION_FILE="${ATI_PUBLIC_VERSION_FILE:-${WORKSPACE_DIR}/.public-image-current-version}"
STATUS_FILE="${ATI_PUBLIC_RELEASE_STATUS_FILE:-${WORKSPACE_DIR}/.weekly-public-release-status}"
PUBLIC_INSTALL_DIR="${ATI_PUBLIC_INSTALL_DIR:-${HOME}/ati-local-runtime}"
LOCK_FILE="${ATI_PUBLIC_RELEASE_LOCK_FILE:-${WORKSPACE_DIR}/.weekly-public-release.lock}"
PID_FILE="${ATI_PUBLIC_RELEASE_PID_FILE:-${WORKSPACE_DIR}/.weekly-public-release.pid}"
OWNER="${ATI_PUBLIC_IMAGE_OWNER:-winglight}"
RELEASE_LOG_DIR="${ATI_PUBLIC_RELEASE_LOG_DIR:-${WORKSPACE_DIR}/logs/public-releases}"
RELEASE_LOG_FILE="${ATI_PUBLIC_RELEASE_LOG_FILE:-${RELEASE_LOG_DIR}/weekly-public-release-$(date -u +%Y%m%dT%H%M%SZ).log}"

# cron commonly supplies a very small PATH.
export PATH="${ATI_CRON_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin}:${PATH:-}"

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy/weekly_public_release.sh
  scripts/deploy/weekly_public_release.sh --detach
  scripts/deploy/weekly_public_release.sh --foreground
  scripts/deploy/weekly_public_release.sh --status
  scripts/deploy/weekly_public_release.sh --follow
  scripts/deploy/weekly_public_release.sh --install-cron
  scripts/deploy/weekly_public_release.sh --show-next-version

The release job updates the Algo Trader and ATI Shared SDK main branches with
ff-only pulls, publishes the next public image version, validates application
imports, updates every VPS application container to the immutable release tag,
and requires full image and health checks before cleanup.
Scheduled public releases build only the native architecture of the build host.

The default invocation starts an SSH-safe background release (--detach).
Use --foreground for cron or supervised execution with a synchronous exit code.
Use --status to inspect its
state, or --follow to stream its log; disconnecting from --follow is safe.
EOF
}

active_release_pid() {
  local pid
  [ -f "$PID_FILE" ] || return 1
  pid="$(tr -d '[:space:]' <"$PID_FILE")"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  printf '%s\n' "$pid"
}

latest_release_log() {
  local latest
  latest="$(find "$RELEASE_LOG_DIR" -maxdepth 1 -type f -name 'weekly-public-release-*.log' -print 2>/dev/null | sort | tail -n 1)"
  [ -n "$latest" ] || return 1
  printf '%s\n' "$latest"
}

show_status() {
  local pid latest running=no
  if pid="$(active_release_pid)"; then
    running=yes
    echo "running=yes"
    echo "pid=${pid}"
  else
    echo "running=no"
  fi
  if [ -f "$STATUS_FILE" ]; then
    if [ "$running" = no ] && grep -qx 'status=running' "$STATUS_FILE"; then
      # SIGKILL, reboot and OOM cannot run EXIT traps. Report the observation
      # without pretending that an absent worker is still making progress.
      awk '/^status=/ { print "status=interrupted"; next }
           /^reason=/ { print "reason=worker is no longer running; inspect log before retrying"; next }
           { print }' "$STATUS_FILE"
    else
      cat "$STATUS_FILE"
    fi
  else
    echo "status=not_started"
  fi
  if latest="$(latest_release_log)"; then
    echo "latest_log=${latest}"
  fi
}

start_detached() {
  local pid existing_pid
  if existing_pid="$(active_release_pid)"; then
    echo "A public release is already running (PID ${existing_pid})."
    echo "Check it with: ${SCRIPT_PATH} --status"
    return 0
  fi
  command -v nohup >/dev/null 2>&1 || { print_error "Required command not found: nohup"; return 1; }
  mkdir -p "$RELEASE_LOG_DIR"
  if command -v setsid >/dev/null 2>&1; then
    nohup setsid env \
      ATI_PUBLIC_RELEASE_DETACHED=1 \
      ATI_PUBLIC_RELEASE_LOG_FILE="$RELEASE_LOG_FILE" \
      bash "$SCRIPT_PATH" --foreground </dev/null >>"$RELEASE_LOG_FILE" 2>&1 &
  else
    nohup env \
      ATI_PUBLIC_RELEASE_DETACHED=1 \
      ATI_PUBLIC_RELEASE_LOG_FILE="$RELEASE_LOG_FILE" \
      bash "$SCRIPT_PATH" --foreground </dev/null >>"$RELEASE_LOG_FILE" 2>&1 &
  fi
  pid=$!
  sleep 1
  if ! kill -0 "$pid" 2>/dev/null && ! active_release_pid >/dev/null; then
    print_error "Detached release failed to start. Check ${RELEASE_LOG_FILE}"
    return 1
  fi
  echo "Detached public release started (PID ${pid})."
  echo "Status: ${SCRIPT_PATH} --status"
  echo "Follow: ${SCRIPT_PATH} --follow"
  echo "Log: ${RELEASE_LOG_FILE}"
}

follow_release() {
  local log_file=""
  command -v tail >/dev/null 2>&1 || { print_error "Required command not found: tail"; return 1; }
  if [ -f "$STATUS_FILE" ]; then
    log_file="$(awk -F= '$1 == "log_file" { sub(/^[^=]*=/, ""); print; exit }' "$STATUS_FILE")"
  fi
  if [ -z "$log_file" ] || [ ! -f "$log_file" ]; then
    log_file="$(latest_release_log)" || { print_error "No public release log found."; return 1; }
  fi
  echo "Following ${log_file} (Ctrl-C only stops following; it does not stop the release)."
  tail -F "$log_file"
}

bump_version() {
  local version="$1" major minor patch
  if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    print_error "Invalid version in ${VERSION_FILE}: ${version}"
    return 1
  fi
  IFS='.' read -r major minor patch <<<"$version"
  major=$((10#$major)); minor=$((10#$minor)); patch=$((10#$patch))
  if [ "$patch" -lt 99 ]; then patch=$((patch + 1)); else minor=$((minor + 1)); patch=0; fi
  printf '%s.%s.%s\n' "$major" "$minor" "$patch"
}

read_current_version() {
  local version
  [ -f "$VERSION_FILE" ] || { print_error "Version file not found: ${VERSION_FILE}"; return 1; }
  version="$(tr -d '[:space:]' <"$VERSION_FILE")"
  bump_version "$version" >/dev/null
  printf '%s\n' "$version"
}

install_cron() {
  local marker="# ati-weekly-public-release" cron_line current_crontab
  command -v crontab >/dev/null 2>&1 || { print_error "crontab is required."; return 1; }
  cron_line="0 6 * * 6 cd ${WORKSPACE_DIR} && bash -o pipefail -c '${SCRIPT_DIR}/weekly_public_release.sh --foreground 2>&1 | logger -t ati-weekly-public-release' ${marker}"
  current_crontab="$(crontab -l 2>/dev/null || true)"
  {
    printf '%s\n' "$current_crontab" | awk -v marker="$marker" 'index($0, marker) == 0'
    printf '%s\n' "$cron_line"
  } | crontab -
  echo "Installed cron schedule: every Saturday at 06:00 (VPS system timezone)."
}

case "${1:-}" in
  "") start_detached; exit $? ;;
  --foreground) ;;
  --detach) start_detached; exit $? ;;
  --status) show_status; exit 0 ;;
  --follow) follow_release; exit $? ;;
  --install-cron) install_cron; exit 0 ;;
  --show-next-version) bump_version "$(read_current_version)"; exit 0 ;;
  --help|-h) usage; exit 0 ;;
  *) print_error "Unknown option: $1"; usage >&2; exit 2 ;;
esac

for command_name in bash docker flock git tee; do
  command -v "$command_name" >/dev/null 2>&1 || { print_error "Required command not found: ${command_name}"; exit 1; }
done
[ -x "$BUILD_SCRIPT" ] || { print_error "Build script is missing: ${BUILD_SCRIPT}"; exit 1; }
[ -x "${PUBLIC_SOURCE_DIR}/scripts/install.sh" ] || { print_error "Public installer source not found: ${PUBLIC_SOURCE_DIR}"; exit 1; }
[ -d "${PUBLIC_INSTALL_DIR}" ] || { print_error "Public installation not found: ${PUBLIC_INSTALL_DIR}"; exit 1; }
[ -d "${SDK_DIR}/.git" ] || { print_error "ATI Shared SDK repository not found: ${SDK_DIR}"; exit 1; }

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "Another public release job is already running; skipping."
  exit 0
fi

release_result="failed"
release_version="unknown"
release_stage="initializing"
release_reason="release command exited before completion"
release_failure_detail=""
release_exit_code=1
release_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
mkdir -p "$RELEASE_LOG_DIR"
if [ "${ATI_PUBLIC_RELEASE_DETACHED:-0}" != "1" ]; then
  exec > >(tee -a "$RELEASE_LOG_FILE") 2>&1
fi

write_status() {
  local rc=$? status_tmp safe_reason
  set +e
  release_exit_code="$rc"
  if [ "$rc" -eq 0 ] && [ "$release_stage" = "completed" ]; then
    release_result="success"
  else
    release_result="failed"
  fi
  safe_reason="${release_reason//$'\n'/ }"
  status_tmp="$(mktemp "${STATUS_FILE}.tmp.XXXXXX")"
  printf 'status=%s\nversion=%s\nstage=%s\nreason=%s\nexit_code=%s\npid=%s\nstarted_at=%s\nlog_file=%s\nretry_command=%s\nfinished_at=%s\n' \
    "$release_result" "$release_version" "$release_stage" "$safe_reason" \
    "$release_exit_code" "$$" "$release_started_at" "$RELEASE_LOG_FILE" \
    "${SCRIPT_PATH} --detach" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$status_tmp"
  mv "$status_tmp" "$STATUS_FILE"
  if [ -f "$PID_FILE" ] && [ "$(tr -d '[:space:]' <"$PID_FILE")" = "$$" ]; then
    rm -f "$PID_FILE"
  fi
}

write_running_status() {
  local status_tmp
  status_tmp="$(mktemp "${STATUS_FILE}.tmp.XXXXXX")"
  printf 'status=running\nversion=%s\nstage=%s\nreason=%s\nexit_code=\npid=%s\nstarted_at=%s\nlog_file=%s\nretry_command=%s\n' \
    "$release_version" "$release_stage" "release in progress" "$$" \
    "$release_started_at" "$RELEASE_LOG_FILE" "${SCRIPT_PATH} --detach" >"$status_tmp"
  mv "$status_tmp" "$STATUS_FILE"
}

set_release_stage() {
  release_stage="$1"
  write_running_status
}

stop_on_error() {
  local rc=$? failed_command="${BASH_COMMAND:-unknown}" failed_line="${BASH_LINENO[0]:-unknown}"
  trap - ERR
  release_result="failed"
  release_exit_code="$rc"
  release_reason="${release_failure_detail:-command failed at line ${failed_line} with exit code ${rc}: ${failed_command}}"
  print_error "Public release stopped during ${release_stage}."
  print_error "Exit code ${rc} at line ${failed_line}: ${failed_command}"
  print_error "Full release log: ${RELEASE_LOG_FILE}"
  exit "$rc"
}

trap write_status EXIT
trap stop_on_error ERR
trap 'release_reason="release interrupted by SIGTERM"; exit 143' TERM
trap 'release_reason="release interrupted by SIGINT"; exit 130' INT
printf '%s\n' "$$" >"$PID_FILE"
write_running_status

sync_repository() {
  local repo="$1" label="$2" branch
  branch="$(git -C "$repo" branch --show-current)"
  [ "$branch" = "main" ] || { print_error "${label} must be on main, found: ${branch}"; return 1; }
  git -C "$repo" diff --quiet --ignore-submodules=dirty || { print_error "${label} has tracked changes; refusing release."; return 1; }
  git -C "$repo" diff --cached --quiet --ignore-submodules=dirty || { print_error "${label} has staged changes; refusing release."; return 1; }
  retry_network "Pull ${label}" git -C "$repo" pull --ff-only origin main
  echo "${label} source: $(git -C "$repo" rev-parse HEAD)"
}

sync_project_submodules() {
  # A clean but out-of-sync submodule previously caused the public frontend to
  # be built from a commit other than the one pinned by the main repository.
  git -C "$PROJECT_ROOT" submodule foreach --quiet --recursive \
    'git diff --quiet && git diff --cached --quiet' || {
      print_error "A project submodule has tracked changes; refusing release."
      return 1
    }
  retry_network "Sync submodules" git -C "$PROJECT_ROOT" submodule update --init --recursive --checkout
  if git -C "$PROJECT_ROOT" submodule status --recursive | grep -Eq '^[-+U]'; then
    print_error "A project submodule is not at its pinned commit; refusing release."
    return 1
  fi
  git -C "$PROJECT_ROOT" submodule status --recursive
}

validate_image_import() {
  local image="$1" statement="$2"
  echo "Validating image import: ${image}"
  retry_network "Pull ${image}" docker pull "$image"
  docker run --rm --pull never --entrypoint python "$image" -c "$statement"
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
  release_failure_detail="Health check failed: ${container} (${state:-missing}); endpoint=http://127.0.0.1:${port}${health_path}"
  print_error "$release_failure_detail"
  docker logs --tail 120 "$container" >&2 || true
  return 1
}

validate_running_version() {
  local expected="$1"
  if ! docker exec algo-trader-backend python -c \
    "import json, urllib.request; actual = json.load(urllib.request.urlopen('http://127.0.0.1:8000/system/info', timeout=5)).get('version'); assert actual == '${expected}', f'expected ${expected}, got {actual}'"; then
    release_failure_detail="Backend version validation failed: expected ${expected}; endpoint=http://127.0.0.1:8000/system/info"
    print_error "$release_failure_detail"
    return 1
  fi
  echo "Running backend version: ${expected}"
}

APPLICATION_SERVICES=(
  backend
  broker-runner-service
  account-service
  orders-service
  market-data-service
  risk-service
  strategy-spec-service
  audit-service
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
  [strategy-spec-service]=algo-trader-strategy-spec
  [audit-service]=algo-trader-audit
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
  [strategy-spec-service]=strategy-spec-service
  [audit-service]=audit-service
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
  [strategy-spec-service]=8114
  [audit-service]=8109
  [screeners-service]=8116
  [service-watchdog]=8110
)
declare -A SERVICE_HEALTH_PATHS=(
  [screeners-service]=/readyz
  [service-watchdog]=/watchdog/collect/healthz
)
set_runtime_env_value() {
  local key="$1" value="$2" env_file="${PUBLIC_INSTALL_DIR}/.env" tmp
  [ -f "$env_file" ] || { print_error "Runtime environment not found: ${env_file}"; return 1; }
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
      release_failure_detail="Image mismatch: ${container}; expected ${expected}, got ${actual:-missing}"
      print_error "$release_failure_detail"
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
  release_failure_detail="Health check failed: algo-trader-frontend (${state:-missing}); endpoint=http://127.0.0.1/healthz"
  print_error "$release_failure_detail"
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
    *) print_error "Refusing privileged permission repair outside workspace log directories: ${log_dir}"; return 1 ;;
  esac
  command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null || {
    print_error "Cannot repair log directory permissions without passwordless sudo: ${blocked_dir}"
    return 1
  }
  owner_id="$(id -u)"
  group_id="$(id -g)"
  echo "Normalizing log directory ownership for cron cleanup: ${log_dir}"
  sudo -n find "$log_dir" -xdev -type d -exec chown "${owner_id}:${group_id}" {} +
  sudo -n find "$log_dir" -xdev -type d -exec chmod u+rwx {} +
}

# This release entry point updates an existing trading runtime; headless tools
# use install.sh --components research --update and must not start trading here.
verify_trading_release_target() {
  local installed=''
  if [[ -f "$PUBLIC_INSTALL_DIR/.components.env" ]]; then
    installed="$(sed -n 's/^ATI_INSTALLED_COMPONENTS=//p' "$PUBLIC_INSTALL_DIR/.components.env")"
    case "$installed" in
      trading|all) return 0 ;;
      research) print_error 'Trading release refused for headless research-only installation; use its component-aware installer.'; return 1 ;;
      *) print_error 'Invalid installed component scope; trading release refused.'; return 1 ;;
    esac
  fi
  # A compose template alone does not prove a configured trading installation.
  [[ -f "$PUBLIC_INSTALL_DIR/.env" ]] || {
    print_error 'No configured trading installation at release target; no services started.'
    return 1
  }
}
verify_trading_release_target

echo "Synchronizing release source repositories..."
set_release_stage "sync_sources"
# A clean submodule checkout can still make the parent repository appear dirty
# when another deployment checked out a commit other than the parent's pin.
# Normalize that safe drift before applying the parent repository clean gate.
sync_project_submodules
sync_repository "$PROJECT_ROOT" "Algo Trader"
# The parent pull may advance its pins, so synchronize once more afterwards.
sync_project_submodules
sync_repository "$SDK_DIR" "ATI Shared SDK"
sync_repository "$CLOUD_DIR" "ATI Cloud native execution sources"
sync_repository "$ORCHESTRATOR_DIR" "ATI Worker Orchestrator"
sync_repository "$PUBLIC_SOURCE_DIR" "Algo Trader public installer"

set_release_stage "schema_preflight"
python3 "${SCRIPT_DIR}/check_report_archive_schema.py" --public-dir "$PUBLIC_SOURCE_DIR"

current_version="$(read_current_version)"
next_version="$(bump_version "$current_version")"
release_version="$next_version"
echo "Publishing public images: ${current_version} -> ${next_version}"
set_release_stage "build_images"
ATI_PUBLIC_SOURCE_DIR="$PUBLIC_SOURCE_DIR" ATI_CLOUD_SOURCE_DIR="$CLOUD_DIR" "$BUILD_SCRIPT" --owner "$OWNER" --version "$next_version" --platforms "$(native_build_platform)"

set_release_stage "image_validation"
# Import the exact immutable tag before it is allowed to replace the runtime.
# The backend image also runs the watchdog CLI; validate both entry points.
# These checks catch missing COPY directives and mismatched Shared SDK builds.
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/backend:${next_version}" \
  "from src.server.application import create_app; from src.server.config import load_app_settings; from tools.service_watchdog import main as watchdog_main; from tools.watchdog_events import WatchdogEvents; assert callable(create_app); assert callable(watchdog_main); assert callable(WatchdogEvents); assert load_app_settings().version == '${next_version}'"
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/strategy-spec-service:${next_version}" \
  "from src.strategy_spec_service.application import create_app; assert callable(create_app)"
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/audit-service:${next_version}" \
  "from src.audit_service.application import create_app; assert callable(create_app)"

for service_module in \
  "broker-runner-service|broker_runner" \
  "account-service|account" \
  "orders-service|orders" \
  "market-data-service|market_data" \
  "risk-service|risk_service" \
  "screeners-service|screeners"; do
  validate_image_import \
    "ghcr.io/${OWNER}/algo-trader/${service_module%%|*}:${next_version}" \
    "from src.${service_module##*|}.application import create_app; assert callable(create_app)"
done

validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/orders-service:${next_version}" \
  "from src.orders.performance_service import PerformanceScopeError; assert PerformanceScopeError('ACCOUNT_SCOPE_UNVERIFIED', 'ACCOUNT_UNBOUND').detail['reason'] == 'ACCOUNT_UNBOUND'"
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/broker-runner-service:${next_version}" \
  "from src.broker_runner.performance_scope import PerformanceAccountScopeError; assert PerformanceAccountScopeError('ACCOUNT_SCOPE_UNVERIFIED', 'ACCOUNT_UNBOUND').detail['reason'] == 'ACCOUNT_UNBOUND'"

validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/ati-local-tools:${next_version}" \
  "from ati_shared_sdk.common.historical_runtime.local_cli import main; from ati_shared_sdk.common.market_data.local_download import main as download_main; assert callable(main); assert callable(download_main)"
validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/ati-trading-connector:${next_version}" \
  "from worker_orchestrator.local_connector import main; assert callable(main)"

validate_image_import \
  "ghcr.io/${OWNER}/algo-trader/ati-local-research:${next_version}" \
  "from strategy_studio_service.local_execution_manifest import execution_manifest, validate_package_inventory; validate_package_inventory(); assert execution_manifest(); from worker_orchestrator.local_connector import main; assert callable(main)"

echo "Updating the existing public installation non-interactively..."
set_release_stage "installer"
ATI_ALLOW_UPDATE=1 ATI_UPDATE_IMAGE_TAG="$next_version" \
  ATI_LOCAL_TOOLS_IMAGE="ghcr.io/${OWNER}/algo-trader/ati-local-tools:${next_version}" \
  ATI_TRADING_CONNECTOR_IMAGE="ghcr.io/${OWNER}/algo-trader/ati-trading-connector:${next_version}" \
  ATI_RESEARCH_IMAGE="ghcr.io/${OWNER}/algo-trader/ati-local-research:${next_version}" \
  ATI_INSTALL_DIR="$PUBLIC_INSTALL_DIR" \
  bash "${PUBLIC_SOURCE_DIR}/scripts/install.sh" --non-interactive --update

set_release_stage "runtime_start"
pin_runtime_release "$next_version"
retry_network "Pull runtime images" docker compose -f "${PUBLIC_INSTALL_DIR}/docker-compose.yml" pull "${APPLICATION_SERVICES[@]}"
docker compose -f "${PUBLIC_INSTALL_DIR}/docker-compose.yml" up -d \
  --force-recreate --pull never "${APPLICATION_SERVICES[@]}"

set_release_stage "runtime_validation"
validate_all_services "$next_version"

version_tmp="$(mktemp "${VERSION_FILE}.tmp.XXXXXX")"
printf '%s\n' "$next_version" >"$version_tmp"
mv "$version_tmp" "$VERSION_FILE"
echo "Recorded validated running version: ${next_version}"
set_release_stage "cleanup"

echo "Removing Docker images not used by containers; preserving BuildKit cache..."
docker image prune --all --force
# Keep layer and pip caches for the next release. BuildKit's configured garbage
# collection still bounds cache usage; a release must not wipe reusable cache.

echo "Removing rotated logs older than today..."
log_dirs=(
  "${PROJECT_ROOT}/logs"
  "${WORKSPACE_DIR}/algo-trader-ib/logs"
  "${SDK_DIR}/src/logs"
  "${WORKSPACE_DIR}/cloud/logs"
)
for log_dir in "${log_dirs[@]}"; do
  if [ -d "$log_dir" ]; then
    normalize_log_directory_permissions "$log_dir"
    bash "$LOG_CLEANUP_SCRIPT" "$log_dir"
  fi
done

echo "Weekly public release completed: ${next_version}"
release_stage="completed"
release_reason="release completed successfully"


