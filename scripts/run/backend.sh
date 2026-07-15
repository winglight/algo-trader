#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

usage() {
  cat <<'USAGE'
Usage: scripts/run/backend.sh [--reload|--no-reload] <command> [service...] [uvicorn-args...]

Commands:
  start [service...]    Start selected services: market_data, account, orders, risk, strategy, audit, sim, strategy_studio, strategy_spec, agents, api
  main                  Start only core services: market_data, account, strategy, audit, sim, strategy_studio, strategy_spec, agents, orders, risk, api
  stop                  Stop all backend microservices started via this script
  restart [service]     Stop then start selected services (or a single service)
  api                   Run only the API gateway
  account               Run only the account service
  orders                Run only the orders service
  market-data           Run only the market data service
  risk                  Run only the risk service
  strategy              Run only the strategy service
  optimizer             Run only the optimizer service
  ai-model-ops          Run only the AI Model Ops service (alias: ai_model_ops)
  news                  Run only the News service (alias: news_service)
  audit                 Run only the Audit service (alias: audit_service)
  sim                   Run only the Simulation service (alias: simulation_service)
  strategy_studio       Run only the Strategy Studio service (alias: strategy-studio-service)
  strategy_spec         Run only the Strategy Spec service (alias: strategy-spec-service)
  agents                Run only the Agents service (alias: agents-service)
  -h, --help            Show this help message

Options:
  --reload        Enable uvicorn autoreload
  --no-reload     Disable uvicorn autoreload (default)

For "start", service names immediately after the command limit which services
are started. Remaining arguments are forwarded to the underlying
"python -m uvicorn" invocation(s).

Environment overrides:
  BACKEND_PYTHON              Python interpreter to use (default: python)
  BACKEND_BASE_ENV            Path to base .env file loaded for every service
  BACKEND_HOST                Default bind host for services (default: 0.0.0.0)
  BACKEND_<SERVICE>_HOST      Override bind host for a specific service
  BACKEND_<SERVICE>_PORT      Override listen port for a specific service
  BACKEND_<SERVICE>_ENV       Override env file for a specific service
  BACKEND_AI_MODEL_OPS_PORT   Override port for the AI Model Ops service (default: 8106)
  BACKEND_NEWS_PORT           Override port for the News service (default: 8107)
  BACKEND_AUDIT_PORT          Override port for the Audit service (default: 8109)
  BACKEND_SIM_PORT            Override port for the Simulation service (default: 8111)
  BACKEND_STRATEGY_STUDIO_PORT
                              Override port for the Strategy Studio service (default: 8112)
  BACKEND_STRATEGY_SPEC_PORT  Override port for the Strategy Spec service (default: 8114)
  BACKEND_WATCHDOG_ENABLED    Enable watchdog stack (default: 1)
  STRATEGY_WATCHDOG_ENABLED   Enable standalone strategy watchdog (default: 1)
  STRATEGY_WATCHDOG_STANDALONE
                              When service watchdog is enabled, also start standalone
                              strategy watchdog process (default: 0)
  SERVICE_WATCHDOG_ENABLED    Enable service /healthz watchdog (default: 1)
  SERVICE_WATCHDOG_STRATEGY_STREAM_ENABLED
                              Run strategy stream probe inside service watchdog (default: 1)
  SERVICE_WATCHDOG_STRATEGY_STREAM_INTERVAL
                              Strategy stream probe interval in seconds (default: 300)
  SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_MODE
                              Strategy stream probe restart mode: auto/api/local/docker/disabled
                              (default: auto)
  SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COMMAND
                              Restart command used when strategy stream probe uses local mode
                              (default: ./scripts/run/backend.sh restart strategy)
  SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COOLDOWN
                              Minimum seconds between strategy stream probe restarts
                              (default: WATCHDOG_RESTART_COOLDOWN or 600)
  SERVICE_WATCHDOG_STRATEGY_STREAM_POST_RESTART_GRACE
                              Grace seconds after strategy stream probe restarts before stale checks
                              resume (default: WATCHDOG_POST_RESTART_GRACE or 180)
  SERVICE_WATCHDOG_STARTUP_MAX_WAIT
                              Max seconds to wait for startup readiness before
                              enabling failure counting (default: 300)
  SERVICE_WATCHDOG_MIN_UNHEALTHY_DURATION
                              Require this many seconds of continuous unhealthy
                              state before restart is allowed (default: 60)
  BACKEND_EXIT_RESTART_ENABLED
                              Restart a service process when it exits (default: 1)
  BACKEND_EXIT_RESTART_BASE_DELAY
                              Initial restart backoff in seconds (default: 2)
  BACKEND_EXIT_RESTART_MAX_DELAY
                              Max restart backoff in seconds (default: 60)
  BACKEND_EXIT_RESTART_STABLE_WINDOW
                              Reset restart backoff after this many stable seconds (default: 90)
  BACKEND_EXIT_RESTART_ON_TERM
                              Also restart on intentional TERM/INT exits (130/143); default: 0
  BACKEND_EXIT_RESTART_MANAGED_BY_WATCHDOG
                              When watchdog stack is enabled, let service watchdog own
                              restarts and disable monitor-based auto-restart for
                              service processes (default: 1)
  SERVICE_WATCHDOG_SERVICES   Override health/restart targets:
                              name|health_url|restart_command;...

<SERVICE> placeholders correspond to: API, ACCOUNT, ORDERS, MARKET_DATA,
RISK, STRATEGY, OPTIMIZER, AI_MODEL_OPS, NEWS, AUDIT. Example: BACKEND_ACCOUNT_PORT=8200.
USAGE
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_dir}/../.." && pwd)"
cd "$project_root"
export PYTHONPATH="${project_root}/packages/broker-sdk/src:${project_root}:${project_root}/src${PYTHONPATH:+:${PYTHONPATH}}"

PYTHON_BIN="${BACKEND_PYTHON:-python}"
DEFAULT_HOST="${BACKEND_HOST:-0.0.0.0}"
BASE_ENV_DEFAULT="${project_root}/.env"
BASE_ENV_FALLBACK="${project_root}/.env.example"

BASE_ENV_PATH=""
BASE_ENV_SOURCE=""
SELECTED_ENV_FILE=""
SELECTED_ENV_SOURCE=""

pids=()
pid_names=()
pid_keys=()

service_restart_failures=()
service_last_start_epoch=()

RELOAD_ENABLED=0

SERVICE_ORDER=(
  broker_runner
  market_data
  account
  orders
  risk
  strategy
  optimizer
  ai_model_ops
  news
  audit
  sim
  strategy_studio
  strategy_spec
  agents
  api
)

service_index() {
  local key="$1"
  local i
  for ((i = 0; i < ${#SERVICE_ORDER[@]}; i++)); do
    if [ "${SERVICE_ORDER[$i]}" = "$key" ]; then
      echo "$i"
      return 0
    fi
  done
  echo "-1"
  return 1
}

display_name_to_service_key() {
  local display="$1"
  case "$display" in
    "API Gateway") echo "api" ;;
    "Account Service") echo "account" ;;
    "Orders Service") echo "orders" ;;
    "Market Data Service") echo "market_data" ;;
    "Risk Service") echo "risk" ;;
    "Strategy Service") echo "strategy" ;;
    "Optimizer Service") echo "optimizer" ;;
    "AI Model Ops Service") echo "ai_model_ops" ;;
    "News Service") echo "news" ;;
    "Audit Service") echo "audit" ;;
    "Simulation Service") echo "sim" ;;
    "Strategy Studio Service") echo "strategy_studio" ;;
    "Strategy Spec Service") echo "strategy_spec" ;;
    "Agents Service") echo "agents" ;;
    "Strategy Watchdog") echo "strategy_watchdog" ;;
    "Service Watchdog") echo "service_watchdog" ;;
    *) echo "" ;;
  esac
}

record_service_start() {
  local key="$1"
  local idx
  idx="$(service_index "$key" 2>/dev/null || true)"
  if [ -z "$idx" ] || [ "$idx" -lt 0 ]; then
    return 0
  fi
  service_last_start_epoch[$idx]="$(date +%s)"
}

next_service_restart_backoff_seconds() {
  local key="$1"
  local idx
  idx="$(service_index "$key" 2>/dev/null || true)"
  if [ -z "$idx" ] || [ "$idx" -lt 0 ]; then
    echo "1"
    return 0
  fi

  local now
  now="$(date +%s)"
  local stable_window="${BACKEND_EXIT_RESTART_STABLE_WINDOW:-90}"
  local base_delay="${BACKEND_EXIT_RESTART_BASE_DELAY:-2}"
  local max_delay="${BACKEND_EXIT_RESTART_MAX_DELAY:-60}"

  local failures="${service_restart_failures[$idx]:-0}"
  local last_start="${service_last_start_epoch[$idx]:-0}"
  if [ "$last_start" -gt 0 ] && [ $((now - last_start)) -ge "$stable_window" ]; then
    failures=0
  fi

  local delay="$base_delay"
  local step=0
  while [ "$step" -lt "$failures" ]; do
    delay=$((delay * 2))
    if [ "$delay" -ge "$max_delay" ]; then
      delay="$max_delay"
      break
    fi
    step=$((step + 1))
  done

  service_restart_failures[$idx]=$((failures + 1))
  echo "$delay"
}

is_service_key() {
  case "$1" in
    api|broker_runner|account|orders|market_data|risk|strategy|optimizer|ai_model_ops|news|audit|sim|strategy_studio|strategy_spec|agents) return 0 ;;
    *) return 1 ;;
  esac
}

canonical_service_key() {
  local candidate
  candidate="$(normalise_service_name "$1")"
  case "$candidate" in
    news_service)
      candidate="news"
      ;;
    audit_service)
      candidate="audit"
      ;;
    simulation|sim_service|simulation_service)
      candidate="sim"
      ;;
    strategy_service)
      candidate="strategy"
      ;;
    strategy_studio_service)
      candidate="strategy_studio"
      ;;
    strategy_spec_service)
      candidate="strategy_spec"
      ;;
    agents_service)
      candidate="agents"
      ;;
    ai_model_ops_service)
      candidate="ai_model_ops"
      ;;
    broker_runner_service)
      candidate="broker_runner"
      ;;
  esac
  if is_service_key "$candidate"; then
    printf '%s\n' "$candidate"
    return 0
  fi
  return 1
}

service_has_running_instance() {
  local key="$1"
  local i
  for ((i = 0; i < ${#pids[@]}; i++)); do
    local pid="${pids[$i]:-}"
    local pid_key="${pid_keys[$i]:-}"
    if [ -z "$pid" ] || [ "$pid_key" != "$key" ]; then
      continue
    fi
    if kill -0 "$pid" >/dev/null 2>&1; then
      return 0
    fi
  done

  local port
  port="$(get_service_port "$key" 2>/dev/null || true)"
  if [ -z "$port" ]; then
    return 1
  fi

  local probe_pid
  while IFS= read -r probe_pid; do
    [ -z "$probe_pid" ] && continue
    if kill -0 "$probe_pid" >/dev/null 2>&1; then
      return 0
    fi
  done < <(get_port_pids "$port")

  return 1
}

compact_process_arrays() {
  local -a new_pids=()
  local -a new_names=()
  local -a new_keys=()
  local i
  for ((i = 0; i < ${#pids[@]}; i++)); do
    local pid="${pids[$i]:-}"
    if [ -z "$pid" ]; then
      continue
    fi
    new_pids+=("$pid")
    new_names+=("${pid_names[$i]:-PID $pid}")
    new_keys+=("${pid_keys[$i]:-}")
  done
  pids=()
  pid_names=()
  pid_keys=()
  if [ "${#new_pids[@]}" -gt 0 ]; then
    pids=("${new_pids[@]}")
    pid_names=("${new_names[@]}")
    pid_keys=("${new_keys[@]}")
  fi
}

PID_FILE="${project_root}/logs/backend.pids"

add_pid() {
  local pid="$1"
  if [ -z "$pid" ]; then
    return 0
  fi
  if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
    return 0
  fi
  
  # Check if pid is already in running_pids (dynamic scoping)
  for existing in "${running_pids[@]:-}"; do
    if [ "$existing" = "$pid" ]; then
      return 0
    fi
  done

  if ! kill -0 "$pid" >/dev/null 2>&1; then
    return 0
  fi
  running_pids+=("$pid")
}

ensure_pid_dir() {
  local dir
  dir="$(dirname "$PID_FILE")"
  mkdir -p "$dir"
}

persist_pid_file() {
  ensure_pid_dir
  : >"$PID_FILE"
  local i
  for ((i = 0; i < ${#pids[@]}; i++)); do
    [ -z "${pids[$i]:-}" ] && continue
    printf '%s:%s\n' "${pids[$i]}" "${pid_names[$i]}" >>"$PID_FILE"
  done
}

remove_pid_entries_by_name() {
  local display="$1"
  if [ -z "$display" ] || [ ! -f "$PID_FILE" ]; then
    return
  fi
  local tmp="${PID_FILE}.tmp"
  grep -v ":${display}\$" "$PID_FILE" >"$tmp" 2>/dev/null || true
  mv "$tmp" "$PID_FILE" 2>/dev/null || true
}

append_pid_entry() {
  local pid="$1"
  local display="$2"
  if [ -z "$pid" ] || [ -z "$display" ]; then
    return
  fi
  ensure_pid_dir
  printf '%s:%s\n' "$pid" "$display" >>"$PID_FILE"
}

remove_pid_file() {
  rm -f "$PID_FILE" >/dev/null 2>&1 || true
}

get_service_module() {
  case "$1" in
    api) echo "src.server.application:create_app" ;;
    broker_runner) echo "src.broker_runner.application:create_app" ;;
    account) echo "src.account.application:create_app" ;;
    orders) echo "src.orders.application:create_app" ;;
    market_data) echo "src.market_data.application:create_app" ;;
    risk) echo "src.risk_service.application:create_app" ;;
    strategy) echo "src.strategy_service.application:create_app" ;;
    optimizer) echo "src.optimizer_service.application:create_app" ;;
    ai_model_ops) echo "src.ai_model_ops.main:create_app" ;;
    news) echo "src.news_service.main:create_app" ;;
    audit) echo "src.audit_service.main:create_app" ;;
    sim) echo "src.sim_service.application:create_app" ;;
    strategy_studio) echo "src.strategy_studio_service.application:create_app" ;;
    strategy_spec) echo "src.strategy_spec_service.application:create_app" ;;
    agents) echo "src.agents_service.main:create_app" ;;
    *) return 1 ;;
  esac
}

get_service_default_port() {
  case "$1" in
    api) echo 8000 ;;
    broker_runner) echo 8115 ;;
    account) echo 8100 ;;
    orders) echo 8101 ;;
    market_data) echo 8102 ;;
    risk) echo 8103 ;;
    strategy) echo 8104 ;;
    optimizer) echo 8105 ;;
    ai_model_ops) echo 8106 ;;
    news) echo 8107 ;;
    audit) echo 8109 ;;
    sim) echo 8111 ;;
    strategy_studio) echo 8112 ;;
    strategy_spec) echo 8114 ;;
    agents) echo 8113 ;;
    *) return 1 ;;
  esac
}

get_service_display_name() {
  case "$1" in
    api) echo "API Gateway" ;;
    broker_runner) echo "Broker Runner Service" ;;
    account) echo "Account Service" ;;
    orders) echo "Orders Service" ;;
    market_data) echo "Market Data Service" ;;
    risk) echo "Risk Service" ;;
    strategy) echo "Strategy Service" ;;
    optimizer) echo "Optimizer Service" ;;
    ai_model_ops) echo "AI Model Ops Service" ;;
    news) echo "News Service" ;;
    audit) echo "Audit Service" ;;
    sim) echo "Simulation Service" ;;
    strategy_studio) echo "Strategy Studio Service" ;;
    strategy_spec) echo "Strategy Spec Service" ;;
    agents) echo "Agents Service" ;;
    service_watchdog) echo "Service Watchdog" ;;
    *) echo "$1" ;;
  esac
}

get_service_default_env() {
  case "$1" in
    api) echo "${project_root}/.env" ;;
    broker_runner) echo "${project_root}/config/broker_runner_service.env" ;;
    account) echo "${project_root}/config/account_service.env" ;;
    orders) echo "${project_root}/config/orders_service.env" ;;
    market_data) echo "${project_root}/config/market_data_service.env" ;;
    risk) echo "${project_root}/config/risk_service.env" ;;
    strategy) echo "${project_root}/config/strategy_service.env" ;;
    optimizer) echo "${project_root}/config/optimizer_service.env" ;;
    ai_model_ops) echo "${project_root}/config/ai_model_ops_service.env" ;;
    news) echo "${project_root}/config/news_service.env" ;;
    audit) echo "${project_root}/config/audit_service.env" ;;
    sim) echo "${project_root}/config/sim_service.env" ;;
    strategy_studio) echo "${project_root}/config/strategy_studio_service.env" ;;
    strategy_spec) echo "${project_root}/config/strategy_spec_service.env" ;;
    agents) echo "${project_root}/config/agents_service.env" ;;
    service_watchdog) echo "${project_root}/config/service_watchdog.env" ;;
    *) return 1 ;;
  esac
}

get_service_fallback_env() {
  case "$1" in
    api) echo "${project_root}/.env.example" ;;
    broker_runner) echo "${project_root}/config/broker_runner_service.env.example" ;;
    account) echo "${project_root}/config/account_service.env.example" ;;
    orders) echo "${project_root}/config/orders_service.env.example" ;;
    market_data) echo "${project_root}/config/market_data_service.env.example" ;;
    risk) echo "${project_root}/config/risk_service.env.example" ;;
    strategy) echo "${project_root}/config/strategy_service.env.example" ;;
    optimizer) echo "${project_root}/config/optimizer_service.env.example" ;;
    ai_model_ops) echo "${project_root}/config/ai_model_ops_service.env.example" ;;
    news) echo "${project_root}/config/news_service.env.example" ;;
    audit) echo "${project_root}/config/audit_service.env.example" ;;
    sim) echo "${project_root}/config/sim_service.env.example" ;;
    strategy_studio) echo "${project_root}/config/strategy_studio_service.env.example" ;;
    strategy_spec) echo "${project_root}/config/strategy_spec_service.env.example" ;;
    agents) echo "${project_root}/config/agents_service.env.example" ;;
    service_watchdog) echo "${project_root}/config/service_watchdog.env.example" ;;
    *) return 1 ;;
  esac
}

is_truthy() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
      return 0
      ;;
  esac
  return 1
}

get_service_default_log() {
  local log_path=""
  case "$1" in
    api) log_path="${project_root}/logs/algo_trader_backend/algo_trader_backend.log" ;;
    broker_runner) log_path="${project_root}/logs/broker_runner/broker_runner.log" ;;
    account) log_path="${project_root}/logs/account_service/account_service.log" ;;
    orders) log_path="${project_root}/logs/orders_service/orders_service.log" ;;
    market_data) log_path="${project_root}/logs/market_data_service/market_data_service.log" ;;
    risk) log_path="${project_root}/logs/risk_service/risk_service.log" ;;
    strategy) log_path="${project_root}/logs/strategy_service/strategy_service.log" ;;
    optimizer) log_path="${project_root}/logs/optimizer_service/optimizer_service.log" ;;
    ai_model_ops) log_path="${project_root}/logs/ai_model_ops_service/ai_model_ops_service.log" ;;
    news) log_path="${project_root}/logs/news_service/news_service.log" ;;
    audit) log_path="${project_root}/logs/audit_service/audit_service.log" ;;
    sim) log_path="${project_root}/logs/sim_service/sim_service.log" ;;
    strategy_studio) log_path="${project_root}/logs/strategy_studio_service/strategy_studio_service.log" ;;
    strategy_spec) log_path="${project_root}/logs/strategy_spec_service/strategy_spec_service.log" ;;
    agents) log_path="${project_root}/logs/agents_service/agents_service.log" ;;
    *) return 1 ;;
  esac
  if is_truthy "${BACKEND_LOG_DATE_SUFFIX:-}"; then
    log_path="${log_path}.$(date +%Y-%m-%d)"
  fi
  printf '%s\n' "$log_path"
}

info() {
  printf '%s\n' "[backend] $*" || true
}

warn() {
  printf '%s\n' "[backend] WARNING: $*" >&2 || true
}

get_port_pids() {
  local port="$1"
  local -a port_pids=()
  if command -v lsof >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      port_pids+=("$pid")
    done < <(lsof -nP -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | sort -u || true)
  elif command -v ss >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      port_pids+=("$pid")
    done < <(
      ss -ltnp 2>/dev/null | awk -v p=":${port} " '
        $0 ~ p {
          while (match($0, /pid=([0-9]+)/, m)) {
            print m[1]
            $0 = substr($0, RSTART + RLENGTH)
          }
        }
      ' | sort -u
    )
  fi
  if [ "${#port_pids[@]}" -gt 0 ]; then
    printf '%s\n' "${port_pids[@]}"
  fi
}

normalise_service_name() {
  local raw
  raw="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  raw="$(printf '%s' "$raw" | tr '-' '_')"
  echo "$raw"
}

ensure_python() {
  if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "Python interpreter not found: $PYTHON_BIN" >&2
    exit 1
  fi
  if ! "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import sys
raise SystemExit(0 if sys.version_info >= (3, 11) else 1)
PY
  then
    echo "Python 3.11+ is required by backend services (detected: $("$PYTHON_BIN" -V 2>/dev/null || echo unknown))" >&2
    echo "Hint: conda activate py311, or set BACKEND_PYTHON to a Python 3.11+ interpreter." >&2
    exit 1
  fi
}

ensure_uvicorn() {
  if ! "$PYTHON_BIN" -m uvicorn --help >/dev/null 2>&1; then
    echo "uvicorn is required but was not found in the current environment" >&2
    exit 1
  fi
}

select_base_env() {
  if [ -n "${BACKEND_BASE_ENV:-}" ]; then
    if [ -f "$BACKEND_BASE_ENV" ]; then
      BASE_ENV_PATH="$BACKEND_BASE_ENV"
      BASE_ENV_SOURCE="override"
      return 0
    fi
    warn "Base environment override not found: $BACKEND_BASE_ENV"
  fi
  if [ -f "$BASE_ENV_DEFAULT" ]; then
    BASE_ENV_PATH="$BASE_ENV_DEFAULT"
    BASE_ENV_SOURCE="default"
    return 0
  fi
  if [ -f "$BASE_ENV_FALLBACK" ]; then
    BASE_ENV_PATH="$BASE_ENV_FALLBACK"
    BASE_ENV_SOURCE="example"
    return 0
  fi
  BASE_ENV_PATH=""
  BASE_ENV_SOURCE=""
  return 1
}

select_service_env() {
  local key="$1"
  SELECTED_ENV_FILE=""
  SELECTED_ENV_SOURCE=""

  local upper_key
  upper_key="$(printf '%s' "$key" | tr '[:lower:]' '[:upper:]')"
  upper_key="$(printf '%s' "$upper_key" | tr '-' '_')"
  local override_var="BACKEND_${upper_key}_ENV"
  local override_path="${!override_var:-}"

  if [ -n "$override_path" ]; then
    if [ -f "$override_path" ]; then
      SELECTED_ENV_FILE="$override_path"
      SELECTED_ENV_SOURCE="override"
      return 0
    fi
    warn "Environment override for $(get_service_display_name "$key") not found: $override_path"
  fi

  local default_path
  default_path="$(get_service_default_env "$key" 2>/dev/null || true)"
  if [ -n "$default_path" ] && [ -f "$default_path" ]; then
    SELECTED_ENV_FILE="$default_path"
    SELECTED_ENV_SOURCE="default"
    return 0
  fi

  local fallback_path
  fallback_path="$(get_service_fallback_env "$key" 2>/dev/null || true)"
  if [ -n "$fallback_path" ] && [ -f "$fallback_path" ]; then
    SELECTED_ENV_FILE="$fallback_path"
    SELECTED_ENV_SOURCE="example"
    return 0
  fi

  return 1
}

apply_env_files() {
  local service_key="${1:-}"
  local service_env="${2:-}"
  if [ "$service_key" != "strategy_studio" ] && [ -n "$BASE_ENV_PATH" ] && [ -f "$BASE_ENV_PATH" ]; then
    load_env_file "$BASE_ENV_PATH"
  fi
  if [ -n "$service_env" ] && [ -f "$service_env" ]; then
    load_env_file "$service_env"
  fi
}

load_env_file() {
  local env_path="$1"
  [ -z "$env_path" ] && return 0
  [ ! -f "$env_path" ] && return 0
  local line key value trimmed
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    trimmed="${line#"${line%%[![:space:]]*}"}"
    trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
    [ -z "$trimmed" ] && continue
    case "$trimmed" in
      \#*) continue ;;
    esac
    if [ "${trimmed#export }" != "$trimmed" ]; then
      trimmed="${trimmed#export }"
    fi
    if [ "${trimmed#*=}" = "$trimmed" ]; then
      continue
    fi
    key="${trimmed%%=*}"
    value="${trimmed#*=}"
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [[ "$value" != \"* && "$value" != \'* ]]; then
      value="${value%%\ #*}"
    fi
    if [[ "$value" == \"*\" && "$value" == *\" ]]; then
      if [ "${#value}" -ge 2 ]; then
        value="${value:1:${#value}-2}"
      else
        value=""
      fi
    elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
      if [ "${#value}" -ge 2 ]; then
        value="${value:1:${#value}-2}"
      else
        value=""
      fi
    fi
    if [ -n "$key" ]; then
      export "$key=$value"
    fi
  done <"$env_path"
}

apply_service_runtime_defaults() {
  local key="$1"
  case "$key" in
    strategy_studio)
      # The Studio event forwarder uses its dedicated Redis connection.  Mirror
      # the container launcher for command-line development so crawl progress
      # is published to the WebSocket topic instead of being silently absent.
      if [ -z "${STRATEGY_STUDIO_REDIS_URL:-}" ] && [ -n "${REDIS_URL:-}" ]; then
        local redis_base redis_query
        if [[ "$REDIS_URL" == *\?* ]]; then
          redis_base="${REDIS_URL%%\?*}"
          redis_query="?${REDIS_URL#*\?}"
        else
          redis_base="$REDIS_URL"
          redis_query=""
        fi
        if [[ "$redis_base" == */[0-9]* ]]; then
          STRATEGY_STUDIO_REDIS_URL="${redis_base%/*}/2${redis_query}"
        else
          STRATEGY_STUDIO_REDIS_URL="${redis_base%/}/2${redis_query}"
        fi
        export STRATEGY_STUDIO_REDIS_URL
      fi
      ;;
    ai_model_ops)
      ;;
    news)
      ;;
    audit)
      ;;
    sim)
      ;;
    backtest)
      ;;
  esac
}

get_service_port() {
  local key="$1"
  local upper_key
  upper_key="$(printf '%s' "$key" | tr '[:lower:]' '[:upper:]')"
  upper_key="$(printf '%s' "$upper_key" | tr '-' '_')"
  local var_name="BACKEND_${upper_key}_PORT"
  local override="${!var_name:-}"
  if [ -n "$override" ]; then
    echo "$override"
  else
    get_service_default_port "$key"
  fi
}

get_service_host() {
  local key="$1"
  local upper_key
  upper_key="$(printf '%s' "$key" | tr '[:lower:]' '[:upper:]')"
  upper_key="$(printf '%s' "$upper_key" | tr '-' '_')"
  local var_name="BACKEND_${upper_key}_HOST"
  local override="${!var_name:-}"
  if [ -n "$override" ]; then
    echo "$override"
  else
    echo "$DEFAULT_HOST"
  fi
}

pid_matches_service_module() {
  local key="$1"
  local pid="$2"

  if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
    return 1
  fi
  if ! kill -0 "$pid" >/dev/null 2>&1; then
    return 1
  fi
  if ! command -v ps >/dev/null 2>&1; then
    return 1
  fi

  local module
  module="$(get_service_module "$key" 2>/dev/null || true)"
  if [ -z "$module" ]; then
    return 1
  fi

  local cmdline
  cmdline="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  if [ -z "$cmdline" ]; then
    return 1
  fi

  case "$cmdline" in
    *"$module"*) return 0 ;;
    *) return 1 ;;
  esac
}

kill_pid_group() {
  local pid="$1"
  if [ -z "$pid" ]; then
    return 0
  fi
  if ! kill -- -"$pid" >/dev/null 2>&1; then
    kill "$pid" >/dev/null 2>&1 || true
  fi
}

wait_for_pid_exit() {
  local pid="$1"
  local attempts=100
  local delay=0.1
  while [ "$attempts" -gt 0 ]; do
    if ! kill -0 "$pid" >/dev/null 2>&1; then
      return 0
    fi
    attempts=$((attempts - 1))
    sleep "$delay"
  done
  return 1
}

stop_services_from_file() {
  if [ ! -f "$PID_FILE" ]; then
    info "No running backend services found"
    return 1
  fi

  local line
  local any_active=0
  local -a entries=()
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    entries+=("$line")
  done <"$PID_FILE"

  if [ "${#entries[@]}" -eq 0 ]; then
    info "No running backend services found"
    remove_pid_file
    return 1
  fi

  local entry
  for entry in "${entries[@]}"; do
    local pid="${entry%%:*}"
    local name="${entry#*:}"
    if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      continue
    fi
    if kill -0 "$pid" >/dev/null 2>&1; then
      any_active=1
      info "Stopping ${name:-PID $pid} (PID $pid)"
      kill_pid_group "$pid"
    fi
  done

  local status=1
  if [ "$any_active" -eq 1 ]; then
    for entry in "${entries[@]}"; do
      local pid="${entry%%:*}"
      if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
        continue
      fi
      wait_for_pid_exit "$pid" || true
    done
    info "All backend services stopped"
    status=0
  else
    info "No backend service processes are currently running"
  fi

  remove_pid_file
  return "$status"
}

stop_services_by_port() {
  if ! command -v lsof >/dev/null 2>&1; then
    warn "lsof command not found; cannot scan for occupied backend ports"
    return 1
  fi

  local stopped_any=0
  local service
  for service in "${SERVICE_ORDER[@]}"; do
    local port
    port="$(get_service_port "$service" 2>/dev/null || true)"
    if [ -z "$port" ]; then
      continue
    fi

    local -a port_pids=()
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      port_pids+=("$pid")
    done < <(get_port_pids "$port")

    if [ "${#port_pids[@]}" -eq 0 ]; then
      continue
    fi

    local pid
    for pid in "${port_pids[@]}"; do
      if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
        continue
      fi
      stopped_any=1
      info "Force stopping process on port $port (PID $pid)"
      kill -9 "$pid" >/dev/null 2>&1 || true
    done
  done

  if [ "$stopped_any" -eq 1 ]; then
    info "Backend service ports have been cleared"
    return 0
  fi

  info "No backend service processes were detected on the expected ports"
  return 1
}

stop_services_by_logs() {
  if ! command -v lsof >/dev/null 2>&1; then
    warn "lsof command not found; cannot scan for orphan service processes by log file"
    return 1
  fi

  local stopped_any=0
  local service
  for service in "${SERVICE_ORDER[@]}"; do
    local log_file
    log_file="$(get_service_default_log "$service" 2>/dev/null || true)"
    if [ -z "$log_file" ] || [ ! -f "$log_file" ]; then
      continue
    fi

    local -a log_pids=()
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      log_pids+=("$pid")
    done < <(lsof -t -c python -- "$log_file" 2>/dev/null | sort -u || true)

    if [ "${#log_pids[@]}" -eq 0 ]; then
      continue
    fi

    local display
    display="$(get_service_display_name "$service")"
    local pid
    for pid in "${log_pids[@]}"; do
      if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
        continue
      fi
      if ! kill -0 "$pid" >/dev/null 2>&1; then
        continue
      fi
      stopped_any=1
      info "Force stopping ${display} orphan process from log file (PID $pid)"
      kill -9 "$pid" >/dev/null 2>&1 || true
    done
  done

  if [ "$stopped_any" -eq 1 ]; then
    info "Backend orphan processes tied to service logs have been cleared"
    return 0
  fi

  return 1
}

stop_watchdog_by_logs() {
  if ! command -v lsof >/dev/null 2>&1; then
    return 1
  fi

  local stopped_any=0
  local log_file
  for log_file in \
    "${project_root}/logs/strategy_watchdog.log" \
    "${project_root}/logs/service_watchdog.log"; do
    if [ ! -f "$log_file" ]; then
      continue
    fi

    local -a log_pids=()
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      log_pids+=("$pid")
    done < <(lsof -t -c python -- "$log_file" 2>/dev/null | sort -u || true)

    if [ "${#log_pids[@]}" -eq 0 ]; then
      continue
    fi

    local pid
    for pid in "${log_pids[@]}"; do
      if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
        continue
      fi
      if ! kill -0 "$pid" >/dev/null 2>&1; then
        continue
      fi
      stopped_any=1
      info "Force stopping watchdog process from log file (PID $pid)"
      kill -9 "$pid" >/dev/null 2>&1 || true
    done
  done

  if [ "$stopped_any" -eq 1 ]; then
    info "Watchdog orphan processes tied to logs have been cleared"
    return 0
  fi

  return 1
}

cleanup_service_log_orphans() {
  local key="$1"
  local port="$2"
  local display="$3"

  if ! command -v lsof >/dev/null 2>&1; then
    return 0
  fi

  local service_log=""
  service_log="$(get_service_default_log "$key" 2>/dev/null || true)"
  if [ -z "$service_log" ] || [ ! -f "$service_log" ]; then
    return 0
  fi

  local -a log_pids=()
  while IFS= read -r pid; do
    [ -z "$pid" ] && continue
    log_pids+=("$pid")
  done < <(lsof -t -c python -- "$service_log" 2>/dev/null | sort -u || true)
  if [ "${#log_pids[@]}" -eq 0 ]; then
    return 0
  fi

  local -a port_pids=()
  if [ -n "$port" ]; then
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      port_pids+=("$pid")
    done < <(get_port_pids "$port")
  fi

  local reclaimed=0
  local pid
  for pid in "${log_pids[@]}"; do
    if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      continue
    fi
    if ! kill -0 "$pid" >/dev/null 2>&1; then
      continue
    fi
    # Service logs can be shared; only reclaim processes that match the
    # service module we are targeting.
    if ! pid_matches_service_module "$key" "$pid"; then
      continue
    fi

    local on_service_port=0
    if [ "${#port_pids[@]}" -gt 0 ]; then
      local port_pid
      for port_pid in "${port_pids[@]}"; do
        if [ "$port_pid" = "$pid" ]; then
          on_service_port=1
          break
        fi
      done
    fi
    if [ "$on_service_port" -eq 1 ]; then
      continue
    fi

    reclaimed=1
    warn "Reclaiming orphan ${display} process tied to ${service_log} (PID $pid)"
    kill_pid_group "$pid"
  done

  if [ "$reclaimed" -eq 0 ]; then
    return 0
  fi

  for pid in "${log_pids[@]}"; do
    if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      continue
    fi
    if ! kill -0 "$pid" >/dev/null 2>&1; then
      continue
    fi
    if ! pid_matches_service_module "$key" "$pid"; then
      continue
    fi

    local on_service_port=0
    if [ "${#port_pids[@]}" -gt 0 ]; then
      local port_pid
      for port_pid in "${port_pids[@]}"; do
        if [ "$port_pid" = "$pid" ]; then
          on_service_port=1
          break
        fi
      done
    fi
    if [ "$on_service_port" -eq 1 ]; then
      continue
    fi

    warn "Force killing orphan ${display} process (PID $pid)"
    kill -9 "$pid" >/dev/null 2>&1 || true
  done
}

stop_single_service() {
  local key="$1"
  local display
  display="$(get_service_display_name "$key")"
  local port
  port="$(get_service_port "$key" 2>/dev/null || true)"
  local -a pids_to_stop=()

  if [ -f "$PID_FILE" ]; then
    while IFS= read -r entry; do
      [ -z "$entry" ] && continue
      local pid="${entry%%:*}"
      local name="${entry#*:}"
      if [ "$name" = "$display" ]; then
        if pid_matches_service_module "$key" "$pid"; then
          pids_to_stop+=("$pid")
        fi
      fi
    done <"$PID_FILE"
  fi

  if [ -n "$port" ]; then
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      pids_to_stop+=("$pid")
    done < <(get_port_pids "$port")
  fi

  local service_log=""
  service_log="$(get_service_default_log "$key" 2>/dev/null || true)"
  if [ -n "$service_log" ] && [ -f "$service_log" ] && command -v lsof >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      if pid_matches_service_module "$key" "$pid"; then
        pids_to_stop+=("$pid")
      fi
    done < <(lsof -t -c python -- "$service_log" 2>/dev/null | sort -u || true)
  fi

  if [ "${#pids_to_stop[@]}" -gt 0 ]; then
    local pid
    for pid in "${pids_to_stop[@]}"; do
      if kill -0 "$pid" >/dev/null 2>&1; then
        info "Stopping ${display} (PID $pid)"
        kill_pid_group "$pid"
      fi
    done
    for pid in "${pids_to_stop[@]}"; do
      if kill -0 "$pid" >/dev/null 2>&1; then
        wait_for_pid_exit "$pid" || true
      fi
    done
    for pid in "${pids_to_stop[@]}"; do
      if kill -0 "$pid" >/dev/null 2>&1; then
        warn "Force killing ${display} (PID $pid)"
        kill -9 "$pid" >/dev/null 2>&1 || true
      fi
    done
  fi

  if [ -n "$port" ]; then
    local -a remaining_port_pids=()
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      remaining_port_pids+=("$pid")
    done < <(get_port_pids "$port")
    if [ "${#remaining_port_pids[@]}" -gt 0 ]; then
      local pid
      for pid in "${remaining_port_pids[@]}"; do
        if kill -0 "$pid" >/dev/null 2>&1; then
          warn "Force reclaiming ${display} port ${port} from PID $pid"
          kill -9 "$pid" >/dev/null 2>&1 || true
        fi
      done
    fi
  fi
  remove_pid_entries_by_name "$display"
}

restart_single_service() {
  local key="$1"
  stop_single_service "$key"
  if ! run_service "$key" background; then
    local display_failed
    display_failed="$(get_service_display_name "$key")"
    warn "Failed to restart ${display_failed}; will retry later"
    return 1
  fi
  local display
  display="$(get_service_display_name "$key")"
  local count="${#pids[@]}"
  if [ "$count" -gt 0 ]; then
    local idx=$((count - 1))
    local new_pid="${pids[$idx]}"
    if [ -n "$new_pid" ]; then
      append_pid_entry "$new_pid" "$display"
    fi
  fi
  return 0
}

stop_multiprocessing_orphans() {
  if command -v pkill >/dev/null 2>&1; then
    pkill -f "multiprocessing.spawn" >/dev/null 2>&1 || true
    pkill -f "multiprocessing.resource_tracker" >/dev/null 2>&1 || true
  fi
}

stop_conflicting_service() {
  local display="$1"
  local port="$2"
  if [ ! -f "$PID_FILE" ]; then
    return 1
  fi
  local -a candidate_pids=()
  while IFS= read -r entry; do
    [ -z "$entry" ] && continue
    local pid="${entry%%:*}"
    local name="${entry#*:}"
    if [ "$name" != "$display" ]; then
      continue
    fi
    if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      continue
    fi
    if kill -0 "$pid" >/dev/null 2>&1; then
      candidate_pids+=("$pid")
    fi
  done <"$PID_FILE"

  if [ "${#candidate_pids[@]}" -eq 0 ]; then
    return 1
  fi

  local pid
  for pid in "${candidate_pids[@]}"; do
    info "Stopping ${display} (PID $pid) to free port ${port}"
    kill_pid_group "$pid"
  done
  for pid in "${candidate_pids[@]}"; do
    wait_for_pid_exit "$pid" || true
  done
  return 0
}

ensure_port_available() {
  local key="$1"
  local display="$2"
  local port="$3"
  local -a port_pids=()
  while IFS= read -r pid; do
    [ -z "$pid" ] && continue
    port_pids+=("$pid")
  done < <(get_port_pids "$port")

  if [ "${#port_pids[@]}" -eq 0 ]; then
    return 0
  fi

  if stop_conflicting_service "$display" "$port"; then
    port_pids=()
    while IFS= read -r pid; do
      [ -z "$pid" ] && continue
      port_pids+=("$pid")
    done < <(get_port_pids "$port")
  fi

  if [ "${#port_pids[@]}" -gt 0 ]; then
    local pid
    for pid in "${port_pids[@]}"; do
      if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
        continue
      fi
      warn "Force reclaiming ${display} port ${port} from PID $pid"
      kill -9 "$pid" >/dev/null 2>&1 || true
    done
    return 0
  fi
}

service_status() {
  local key="$1"
  local display
  display="$(get_service_display_name "$key")"
  local port
  port="$(get_service_port "$key" 2>/dev/null || true)"

  local -a running_pids=()

  if [ -f "$PID_FILE" ]; then
    while IFS= read -r entry; do
      [ -z "$entry" ] && continue
      local pid="${entry%%:*}"
      local name="${entry#*:}"
      if [ "$name" = "$display" ]; then
        add_pid "$pid"
      fi
    done <"$PID_FILE"
  fi

  local port_checked=0
  if [ "${#running_pids[@]}" -eq 0 ] && [ -n "$port" ]; then
    port_checked=1
    while IFS= read -r pid; do
      add_pid "$pid"
    done < <(get_port_pids "$port")
  fi

  if [ "${#running_pids[@]}" -gt 0 ]; then
    info "${display} appears to be running (PID(s): ${running_pids[*]})"
    return 0
  fi

  if [ "${#running_pids[@]}" -eq 0 ]; then
    if [ -n "$port" ]; then
      if [ "$port_checked" -eq 0 ]; then
        warn "Unable to inspect port ${port}; install lsof or ss to enable network checks"
      fi
      info "${display} does not appear to be running (no process detected on port ${port})"
    else
      info "${display} does not appear to be running"
    fi
  fi

  return 1
}

run_service() {
  local key="$1"
  local mode="$2"
  shift 2

  local module
  module="$(get_service_module "$key" 2>/dev/null || true)"
  if [ -z "$module" ]; then
    if [ "$mode" = "background" ]; then
      warn "Unknown service: $key"
      return 1
    fi
    echo "Unknown service: $key" >&2
    exit 1
  fi

  local display
  display="$(get_service_display_name "$key")"
  local port
  port="$(get_service_port "$key")"
  local host
  host="$(get_service_host "$key")"

  if [ "$key" = "market_data" ]; then
    cleanup_service_log_orphans "$key" "$port" "$display"
  fi
  if ! ensure_port_available "$key" "$display" "$port"; then
    return 1
  fi

  generate_service_env() {
    case "$1" in
      broker_runner)
        "$PYTHON_BIN" ./scripts/env/generate_broker_runner_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      account)
        "$PYTHON_BIN" ./scripts/env/generate_account_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      orders)
        "$PYTHON_BIN" ./scripts/env/generate_orders_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      market_data)
        "$PYTHON_BIN" ./scripts/env/generate_market_data_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      risk)
        "$PYTHON_BIN" ./scripts/env/generate_risk_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      strategy)
        "$PYTHON_BIN" ./scripts/env/generate_strategy_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      optimizer)
        "$PYTHON_BIN" ./scripts/env/generate_optimizer_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      ai_model_ops)
        "$PYTHON_BIN" ./scripts/env/generate_ai_model_ops_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      news)
        "$PYTHON_BIN" ./scripts/env/generate_news_service_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      audit)
        "$PYTHON_BIN" ./scripts/env/generate_audit_service_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      sim)
        "$PYTHON_BIN" ./scripts/env/generate_sim_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      strategy_studio)
        "$PYTHON_BIN" ./scripts/env/generate_strategy_studio_service_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      strategy_spec)
        "$PYTHON_BIN" ./scripts/env/generate_strategy_spec_service_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      agents)
        "$PYTHON_BIN" ./scripts/env/generate_agents_service_env.py --overwrite >/dev/null 2>&1 || true
        ;;
      service_watchdog)
        "$PYTHON_BIN" ./scripts/env/generate_service_watchdog_env.py --overwrite >/dev/null 2>&1 || true
        ;;
    esac
  }
  service_env_is_stale() {
    local stale_key="$1"
    local stale_path="$2"
    [ -f "$stale_path" ] || return 1
    case "$stale_key" in
      account)
        grep -Eq '^(ACCOUNT_AUTO_CONFIGURE_IB|ACCOUNT_IB_CONNECTION_|IB_GATEWAY_|IB_CLIENT_ID=|IB_MARKET_DATA_)' "$stale_path"
        ;;
      orders)
        grep -Eq '^(ORDERS_AUTO_CONFIGURE_IB|ORDERS_IB_GATEWAY_|IB_GATEWAY_|IB_CLIENT_ID=|IB_MARKET_DATA_)' "$stale_path"
        ;;
      market_data)
        grep -Eq '^(MARKET_DATA_IB_|IB_GATEWAY_|IB_CLIENT_ID=|IB_MARKET_DATA_)' "$stale_path"
        ;;
      risk|strategy|ai_model_ops|news|audit|sim|strategy_studio)
        grep -Eq '^IB_GATEWAY_' "$stale_path"
        ;;
      broker_runner)
        ! grep -q '^REDIS_URL=.*@redis:6379' "$stale_path"
        ;;
      *)
        return 1
        ;;
    esac
  }
  if [ "$key" != "api" ]; then
    local upper_key
    upper_key="$(printf '%s' "$key" | tr '[:lower:]' '[:upper:]')"
    upper_key="$(printf '%s' "$upper_key" | tr '-' '_')"
    local override_var="BACKEND_${upper_key}_ENV"
    local override_path="${!override_var:-}"
    local default_path
    default_path="$(get_service_default_env "$key" 2>/dev/null || true)"
    if [ -z "$override_path" ] && { [ -z "$default_path" ] || [ ! -f "$default_path" ] || service_env_is_stale "$key" "$default_path"; }; then
      generate_service_env "$key"
    fi
  fi
  select_service_env "$key" || true
  local env_file="$SELECTED_ENV_FILE"
  local env_source="$SELECTED_ENV_SOURCE"

  if [ "$key" = "api" ]; then
    local required_env="${project_root}/.env"
    if [ -z "$env_file" ] && [ -f "$required_env" ]; then
      env_file="$required_env"
      env_source="default"
    fi
    if [ -z "$env_file" ]; then
      if [ "$mode" = "background" ]; then
        warn "API Gateway requires an environment file at $required_env"
        return 1
      fi
      echo "API Gateway requires an environment file at $required_env" >&2
      exit 1
    fi
    if [ "$env_source" = "example" ]; then
      if [ "$mode" = "background" ]; then
        warn "API Gateway must not use the example environment; copy ${required_env}.example to ${required_env}"
        return 1
      fi
      echo "API Gateway must not use the example environment; copy ${required_env}.example to ${required_env}" >&2
      exit 1
    fi
  fi

  info "Starting ${display} on ${host}:${port}"
  if [ -n "$env_file" ]; then
    case "$env_source" in
      override)
        info "[${display}] Loading environment override: $env_file"
        ;;
      default)
        info "[${display}] Loading environment: $env_file"
        ;;
      example)
        info "[${display}] Loading example environment: $env_file"
        ;;
    esac
  else
    info "[${display}] No dedicated environment file found; using current environment"
  fi

  local -a uvicorn_cmd=(
    "$PYTHON_BIN"
    -m uvicorn
    "$module"
    --factory
    --host "$host"
    --port "$port"
  )
  if [ "$RELOAD_ENABLED" -eq 1 ]; then
    uvicorn_cmd+=(--reload --reload-dir src)
  fi
  if [ "$#" -gt 0 ]; then
    uvicorn_cmd+=("$@")
  fi

  if [ "$mode" = "background" ]; then
    local service_log=""
    service_log="$(get_service_default_log "$key" 2>/dev/null || true)"
    local redirect_output=0
    if [ -z "$service_log" ]; then
      service_log="${project_root}/logs/${key}.log"
    fi
    if is_truthy "${BACKEND_FORCE_LOG_REDIRECT:-}"; then
      redirect_output=1
    fi
    if [ ! -t 1 ] || [ ! -t 2 ]; then
      redirect_output=1
    fi
    if [ "$redirect_output" -eq 1 ]; then
      mkdir -p "$(dirname "$service_log")"
    fi
    (
      set -euo pipefail
      apply_env_files "$key" "$env_file"
      apply_service_runtime_defaults "$key"
      if [ "$redirect_output" -eq 1 ]; then
        if is_truthy "${BACKEND_TEE_LOGS:-}" && command -v tee >/dev/null 2>&1; then
          if command -v setsid >/dev/null 2>&1; then
            exec setsid "${uvicorn_cmd[@]}" 2>&1 | tee -a "$service_log"
          else
            exec "${uvicorn_cmd[@]}" 2>&1 | tee -a "$service_log"
          fi
        else
          if command -v setsid >/dev/null 2>&1; then
            exec setsid "${uvicorn_cmd[@]}" >>"$service_log" 2>&1
          else
            exec "${uvicorn_cmd[@]}" >>"$service_log" 2>&1
          fi
        fi
      else
        if command -v setsid >/dev/null 2>&1; then
          exec setsid "${uvicorn_cmd[@]}"
        else
          exec "${uvicorn_cmd[@]}"
        fi
      fi
    ) &
    local pid=$!
    pids+=("$pid")
    pid_names+=("$display")
    pid_keys+=("$key")
    record_service_start "$key"
  else
    (
      set -euo pipefail
      apply_env_files "$key" "$env_file"
      apply_service_runtime_defaults "$key"
      exec "${uvicorn_cmd[@]}"
    )
  fi
}

start_services_in_background() {
  for key in "${SERVICE_ORDER[@]}"; do
    if [ "$#" -gt 0 ]; then
      if ! run_service "$key" background "$@"; then
        warn "Failed to start $(get_service_display_name "$key"); continuing startup"
      fi
    else
      if ! run_service "$key" background; then
        warn "Failed to start $(get_service_display_name "$key"); continuing startup"
      fi
    fi
    sleep 3
  done
}

start_selected_services_in_background() {
  local -a requested_services=("$@")
  local -a uvicorn_args=()
  if [ "${#START_UVICORN_ARGS[@]}" -gt 0 ]; then
    uvicorn_args=("${START_UVICORN_ARGS[@]}")
  fi
  for key in "${SERVICE_ORDER[@]}"; do
    local should_start=0
    case "$key" in
      api|broker_runner|account|orders|market_data|risk|strategy|audit|sim|strategy_studio|strategy_spec|agents)
        if [ "${#requested_services[@]}" -eq 0 ]; then
          should_start=1
        else
          local requested_key
          for requested_key in "${requested_services[@]}"; do
            if [ "$requested_key" = "$key" ]; then
              should_start=1
              break
            fi
          done
        fi
        if [ "$should_start" -eq 0 ]; then
          continue
        fi
        if [ "${#uvicorn_args[@]}" -gt 0 ]; then
          if ! run_service "$key" background "${uvicorn_args[@]}"; then
            warn "Failed to start $(get_service_display_name "$key"); continuing startup"
          fi
        elif ! run_service "$key" background; then
          warn "Failed to start $(get_service_display_name "$key"); continuing startup"
        fi
        sleep 5
        ;;
      *)
        ;;
    esac
  done
}

start_main_services_in_background() {
  local -a main_order=(
    broker_runner
    market_data
    account
    strategy
    audit
    sim
    strategy_studio
    strategy_spec
    agents
    orders
    risk
    api
  )
  for key in "${main_order[@]}"; do
    if [ "$#" -gt 0 ]; then
      if ! run_service "$key" background "$@"; then
        warn "Failed to start $(get_service_display_name "$key"); continuing startup"
      fi
    else
      if ! run_service "$key" background; then
        warn "Failed to start $(get_service_display_name "$key"); continuing startup"
      fi
    fi
    sleep 3
  done
}

build_service_watchdog_targets() {
  local api_port
  local account_port
  local orders_port
  local market_data_port
  local risk_port
  local strategy_port
  local audit_port
  local sim_port
  local strategy_studio_port
  local agents_port
  api_port="$(get_service_port "api")"
  account_port="$(get_service_port "account")"
  orders_port="$(get_service_port "orders")"
  market_data_port="$(get_service_port "market_data")"
  risk_port="$(get_service_port "risk")"
  strategy_port="$(get_service_port "strategy")"
  audit_port="$(get_service_port "audit")"
  sim_port="$(get_service_port "sim")"
  strategy_studio_port="$(get_service_port "strategy_studio")"
  agents_port="$(get_service_port "agents")"

  printf '%s' \
"api|http://127.0.0.1:${api_port}/healthz|./scripts/run/backend.sh restart api;\
account|http://127.0.0.1:${account_port}/healthz|./scripts/run/backend.sh restart account;\
orders|http://127.0.0.1:${orders_port}/healthz|./scripts/run/backend.sh restart orders;\
market-data|http://127.0.0.1:${market_data_port}/healthz|./scripts/run/backend.sh restart market-data;\
risk|http://127.0.0.1:${risk_port}/healthz|./scripts/run/backend.sh restart risk;\
strategy|http://127.0.0.1:${strategy_port}/healthz|./scripts/run/backend.sh restart strategy;\
audit|http://127.0.0.1:${audit_port}/healthz|./scripts/run/backend.sh restart audit;\
sim|http://127.0.0.1:${sim_port}/healthz|./scripts/run/backend.sh restart sim;\
strategy_studio|http://127.0.0.1:${strategy_studio_port}/healthz|./scripts/run/backend.sh restart strategy_studio;\
agents|http://127.0.0.1:${agents_port}/healthz|./scripts/run/backend.sh restart agents"
}

start_strategy_watchdog() {
  local enabled="${STRATEGY_WATCHDOG_ENABLED:-1}"
  case "$(printf '%s' "$enabled" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off)
      info "Strategy watchdog disabled by STRATEGY_WATCHDOG_ENABLED=${enabled}"
      return 0
      ;;
  esac

  local delay="${WATCHDOG_STARTUP_DELAY:-15}"
  local interval="${WATCHDOG_INTERVAL:-60}"
  local dom_threshold="${WATCHDOG_DOM_THRESHOLD:-120}"
  local bar_threshold="${WATCHDOG_BAR_THRESHOLD:-120}"
  local restart_cooldown="${WATCHDOG_RESTART_COOLDOWN:-600}"
  local post_restart_grace="${WATCHDOG_POST_RESTART_GRACE:-180}"
  local log_file="${project_root}/logs/strategy_watchdog.log"

  mkdir -p "${project_root}/logs"

  info "Starting strategy watchdog (delay=${delay}s, interval=${interval}s)..."

  BACKEND_PYTHON="$PYTHON_BIN" "$PYTHON_BIN" tools/strategy_watchdog.py \
    --dom-threshold "$dom_threshold" \
    --bar-threshold "$bar_threshold" \
    --restart-mode "${WATCHDOG_RESTART_MODE:-auto}" \
    --max-failures "${WATCHDOG_MAX_FAILURES:-3}" \
    --restart-cooldown "$restart_cooldown" \
    --post-restart-grace "$post_restart_grace" \
    --interval "$interval" \
    --startup-delay "$delay" >>"$log_file" 2>&1 &

  local pid=$!
  if kill -0 "$pid" >/dev/null 2>&1; then
    pids+=("$pid")
    pid_names+=("Strategy Watchdog")
    pid_keys+=("strategy_watchdog")
    append_pid_entry "$pid" "Strategy Watchdog"
  fi
}

start_service_watchdog() {
  "$PYTHON_BIN" ./scripts/env/generate_service_watchdog_env.py --overwrite >/dev/null 2>&1 || true
  local watchdog_env="${project_root}/config/service_watchdog.env"
  local watchdog_env_example="${project_root}/config/service_watchdog.env.example"
  if [ -f "$watchdog_env" ]; then
    info "[Service Watchdog] Loading environment: $watchdog_env"
    load_env_file "$watchdog_env"
  elif [ -f "$watchdog_env_example" ]; then
    info "[Service Watchdog] Loading example environment: $watchdog_env_example"
    load_env_file "$watchdog_env_example"
  fi

  local enabled="${SERVICE_WATCHDOG_ENABLED:-1}"
  case "$(printf '%s' "$enabled" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off)
      info "Service watchdog disabled by SERVICE_WATCHDOG_ENABLED=${enabled}"
      return 0
      ;;
  esac

  local delay="${SERVICE_WATCHDOG_STARTUP_DELAY:-20}"
  local startup_max_wait="${SERVICE_WATCHDOG_STARTUP_MAX_WAIT:-300}"
  local interval="${SERVICE_WATCHDOG_INTERVAL:-60}"
  local timeout="${SERVICE_WATCHDOG_TIMEOUT:-5}"
  local max_failures="${SERVICE_WATCHDOG_MAX_FAILURES:-6}"
  local restart_timeout="${SERVICE_WATCHDOG_RESTART_TIMEOUT:-90}"
  local restart_cooldown="${SERVICE_WATCHDOG_RESTART_COOLDOWN:-180}"
  local min_uptime_before_restart="${SERVICE_WATCHDOG_MIN_UPTIME_BEFORE_RESTART:-120}"
  local min_unhealthy_duration="${SERVICE_WATCHDOG_MIN_UNHEALTHY_DURATION:-60}"
  local strategy_stream_enabled="${SERVICE_WATCHDOG_STRATEGY_STREAM_ENABLED:-1}"
  local strategy_stream_interval="${SERVICE_WATCHDOG_STRATEGY_STREAM_INTERVAL:-60}"
  local strategy_stream_dom_threshold="${WATCHDOG_DOM_THRESHOLD:-120}"
  local strategy_stream_bar_threshold="${WATCHDOG_BAR_THRESHOLD:-120}"
  local strategy_stream_max_failures="${WATCHDOG_MAX_FAILURES:-3}"
  local strategy_stream_restart_mode="${SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_MODE:-auto}"
  local strategy_stream_restart_command="${SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COMMAND:-./scripts/run/backend.sh restart strategy}"
  local strategy_stream_restart_cooldown="${SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COOLDOWN:-${WATCHDOG_RESTART_COOLDOWN:-600}}"
  local strategy_stream_post_restart_grace="${SERVICE_WATCHDOG_STRATEGY_STREAM_POST_RESTART_GRACE:-${WATCHDOG_POST_RESTART_GRACE:-180}}"
  local targets="${SERVICE_WATCHDOG_SERVICES:-$(build_service_watchdog_targets)}"
  local log_file="${project_root}/logs/service_watchdog.log"

  mkdir -p "${project_root}/logs"

  info "Starting service watchdog (delay=${delay}s, interval=${interval}s, max_failures=${max_failures}, min_uptime=${min_uptime_before_restart}s, min_unhealthy=${min_unhealthy_duration}s)..."

  BACKEND_PYTHON="$PYTHON_BIN" "$PYTHON_BIN" tools/service_watchdog.py \
    --services "$targets" \
    --interval "$interval" \
    --startup-delay "$delay" \
    --startup-max-wait "$startup_max_wait" \
    --timeout "$timeout" \
    --max-failures "$max_failures" \
    --restart-timeout "$restart_timeout" \
    --restart-cooldown "$restart_cooldown" \
    --min-uptime-before-restart "$min_uptime_before_restart" \
    --min-unhealthy-duration "$min_unhealthy_duration" \
    --strategy-stream-enabled "$strategy_stream_enabled" \
    --strategy-stream-interval "$strategy_stream_interval" \
    --strategy-stream-dom-threshold "$strategy_stream_dom_threshold" \
    --strategy-stream-bar-threshold "$strategy_stream_bar_threshold" \
    --strategy-stream-max-failures "$strategy_stream_max_failures" \
    --strategy-stream-restart-mode "$strategy_stream_restart_mode" \
    --strategy-stream-restart-command "$strategy_stream_restart_command" \
    --strategy-stream-restart-cooldown "$strategy_stream_restart_cooldown" \
    --strategy-stream-post-restart-grace "$strategy_stream_post_restart_grace" >>"$log_file" 2>&1 &

  local pid=$!
  if kill -0 "$pid" >/dev/null 2>&1; then
    pids+=("$pid")
    pid_names+=("Service Watchdog")
    pid_keys+=("service_watchdog")
    append_pid_entry "$pid" "Service Watchdog"
  fi
}

start_watchdog() {
  local enabled="${BACKEND_WATCHDOG_ENABLED:-1}"
  case "$(printf '%s' "$enabled" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off)
      info "Watchdogs disabled by BACKEND_WATCHDOG_ENABLED=${enabled}"
      return 0
      ;;
  esac

  local service_enabled="${SERVICE_WATCHDOG_ENABLED:-1}"
  local strategy_standalone="${STRATEGY_WATCHDOG_STANDALONE:-0}"

  case "$(printf '%s' "$service_enabled" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off)
      start_strategy_watchdog
      ;;
    *)
      start_service_watchdog
      case "$(printf '%s' "$strategy_standalone" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
          warn "STRATEGY_WATCHDOG_STANDALONE=${strategy_standalone} is ignored; strategy stream probing is merged into service watchdog"
          ;;
        *)
          info "Strategy stream checks are merged into service watchdog; skip standalone strategy watchdog"
          ;;
      esac
      ;;
  esac
}

sync_pids_from_pid_file() {
  if [ ! -f "$PID_FILE" ]; then
    return 0
  fi
  while IFS= read -r entry; do
    [ -z "$entry" ] && continue
    local pid="${entry%%:*}"
    local name="${entry#*:}"
    if [ -z "$pid" ] || ! [[ "$pid" =~ ^[0-9]+$ ]]; then
      continue
    fi
    if ! kill -0 "$pid" >/dev/null 2>&1; then
      continue
    fi
    local exists=0
    local i
    for ((i = 0; i < ${#pids[@]}; i++)); do
      if [ "${pids[$i]}" = "$pid" ]; then
        exists=1
        break
      fi
    done
    if [ "$exists" -eq 0 ]; then
      local key_from_name
      key_from_name="$(display_name_to_service_key "${name:-}")"
      if is_service_key "$key_from_name"; then
        if ! pid_matches_service_module "$key_from_name" "$pid"; then
          continue
        fi
      fi
      pids+=("$pid")
      pid_names+=("${name:-PID $pid}")
      pid_keys+=("$key_from_name")
      if is_service_key "$key_from_name"; then
        record_service_start "$key_from_name"
      fi
    fi
  done <"$PID_FILE"
}

monitor_services() {
  local status=0
  local auto_restart_enabled="${BACKEND_EXIT_RESTART_ENABLED:-1}"
  local restart_on_term="${BACKEND_EXIT_RESTART_ON_TERM:-0}"
  local restart_managed_by_watchdog="${BACKEND_EXIT_RESTART_MANAGED_BY_WATCHDOG:-1}"
  local disable_service_auto_restart=0
  local backend_watchdog_enabled="${BACKEND_WATCHDOG_ENABLED:-1}"
  local service_watchdog_enabled="${SERVICE_WATCHDOG_ENABLED:-1}"

  case "$(printf '%s' "$restart_managed_by_watchdog" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
      case "$(printf '%s' "$backend_watchdog_enabled" | tr '[:upper:]' '[:lower:]')" in
        0|false|no|off)
          ;;
        *)
          case "$(printf '%s' "$service_watchdog_enabled" | tr '[:upper:]' '[:lower:]')" in
            0|false|no|off)
              ;;
            *)
              if [ "$start_watchdog_enabled" -eq 1 ]; then
                disable_service_auto_restart=1
                info "Service watchdog owns restarts; monitor auto-restart for services is disabled"
              fi
              ;;
          esac
          ;;
      esac
      ;;
    *)
      ;;
  esac

  while true; do
    sleep 1
    sync_pids_from_pid_file
    local i
    for ((i = 0; i < ${#pids[@]}; i++)); do
      local pid="${pids[$i]}"
      if [ -z "$pid" ]; then
        continue
      fi
      if ! kill -0 "$pid" >/dev/null 2>&1; then
        local non_child_exit=0
        set +e
        wait "$pid" 2>/dev/null
        status=$?
        set -e
        if [ "$status" -eq 127 ]; then
          non_child_exit=1
        fi
        local name="${pid_names[$i]:-PID $pid}"
        local key="${pid_keys[$i]:-}"
        if [ "$non_child_exit" -eq 1 ]; then
          info "${name} is no longer running (not a child process); skipping exit-status handling"
        elif [ "$status" -eq 0 ]; then
          warn "$name stopped"
        else
          warn "$name exited with status $status"
        fi

        local should_restart=0
        case "$(printf '%s' "$auto_restart_enabled" | tr '[:upper:]' '[:lower:]')" in
          0|false|no|off)
            should_restart=0
            ;;
          *)
            if is_service_key "$key"; then
              if [ "$disable_service_auto_restart" -eq 1 ]; then
                should_restart=0
              else
                should_restart=1
              fi
            fi
            ;;
        esac

        local intentional_exit=0
        case "$status" in
          130|143)
            intentional_exit=1
            ;;
        esac
        case "$(printf '%s' "$restart_on_term" | tr '[:upper:]' '[:lower:]')" in
          1|true|yes|on)
            intentional_exit=0
            ;;
        esac

        if [ "$non_child_exit" -eq 1 ] && [ "$should_restart" -eq 1 ]; then
          if service_has_running_instance "$key"; then
            info "${name} already has another running instance; skip auto-restart"
          else
            local delay
            delay="$(next_service_restart_backoff_seconds "$key")"
            warn "${name} has no running instance after stale PID detection; auto-restart in ${delay}s"
            sleep "$delay"
            if service_has_running_instance "$key"; then
              info "${name} recovered during backoff; skip auto-restart"
            else
              if restart_single_service "$key"; then
                info "${name} auto-restart triggered"
              else
                warn "${name} auto-restart command failed; watchdog will retry"
              fi
            fi
          fi
        elif [ "$should_restart" -eq 1 ] && [ "$intentional_exit" -eq 1 ]; then
          info "${name} exit status ${status} treated as intentional; skip auto-restart"
        elif [ "$should_restart" -eq 1 ]; then
          if service_has_running_instance "$key"; then
            info "${name} already has another running instance; skip auto-restart"
          else
            local delay
            delay="$(next_service_restart_backoff_seconds "$key")"
            warn "${name} will auto-restart in ${delay}s"
            sleep "$delay"
            if service_has_running_instance "$key"; then
              info "${name} recovered during backoff; skip auto-restart"
            else
              if restart_single_service "$key"; then
                info "${name} auto-restart triggered"
              else
                warn "${name} auto-restart command failed; watchdog will retry"
              fi
            fi
          fi
        fi

        pids[$i]=""
        pid_names[$i]=""
        pid_keys[$i]=""
      fi
    done
    compact_process_arrays
    if [ "${#pids[@]}" -eq 0 ]; then
      return "$status"
    fi
  done
}

cleanup() {
  local reason="${1:-EXIT}"
  local status="${2:-0}"
  trap - EXIT INT TERM
  if [ "${#pids[@]}" -gt 0 ]; then
    info "Stopping services..."
    for pid in "${pids[@]}"; do
      if kill -0 "$pid" >/dev/null 2>&1; then
        kill_pid_group "$pid"
      fi
    done
    wait "${pids[@]}" >/dev/null 2>&1 || true
  fi
  remove_pid_file
  if [ "$reason" = "INT" ]; then
    exit 130
  elif [ "$reason" = "TERM" ]; then
    exit 143
  elif [ "$reason" != "EXIT" ]; then
    exit "$status"
  else
    exit "$status"
  fi
}

trap 'cleanup EXIT $?' EXIT
trap 'cleanup INT' INT
trap 'cleanup TERM' TERM

while [ "$#" -gt 0 ]; do
  case "$1" in
    --reload)
      RELOAD_ENABLED=1
      shift
      ;;
    --no-reload)
      RELOAD_ENABLED=0
      shift
      ;;
    *)
      break
      ;;
  esac
done

command="${1:-}"
if [ -z "$command" ]; then
  usage
  exit 1
fi

case "$command" in
  -h|--help|help)
    usage
    exit 0
    ;;
esac

shift || true

declare -a forwarded_args=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --reload)
      RELOAD_ENABLED=1
      ;;
    --no-reload)
      RELOAD_ENABLED=0
      ;;
    *)
      forwarded_args+=("$1")
      ;;
  esac
  shift || true
done
if [ "${#forwarded_args[@]}" -gt 0 ]; then
  set -- "${forwarded_args[@]}"
else
  set --
fi

command="$(normalise_service_name "$command")"
requested_command="$command"
restart_single_service_target=""
start_watchdog_enabled=0
declare -a start_service_targets=()
declare -a START_UVICORN_ARGS=()

if [ "$command" = "restart" ] && [ -n "${1:-}" ]; then
  candidate="$(canonical_service_key "$1" 2>/dev/null || true)"
  if [ -n "$candidate" ] && get_service_module "$candidate" >/dev/null 2>&1; then
    restart_single_service_target="$candidate"
    command="$candidate"
    shift
  fi
fi

if [ "$requested_command" = "restart" ] && [ -z "$restart_single_service_target" ]; then
  start_watchdog_enabled=1
fi
if [ "$requested_command" = "main" ]; then
  start_watchdog_enabled=1
fi
if [ "$requested_command" = "start" ]; then
  start_watchdog_enabled=1
fi

case "$command" in
  news_service)
    command="news"
    ;;
  audit_service)
    command="audit"
    ;;
  simulation_service)
    command="sim"
    ;;
  strategy_studio_service|strategy-studio-service)
    command="strategy_studio"
    ;;
  strategy_spec_service|strategy-spec-service)
    command="strategy_spec"
    ;;
  agents_service|agents-service)
    command="agents"
    ;;
esac

if [ "$command" = "start" ]; then
  while [ "$#" -gt 0 ]; do
    start_target="$(canonical_service_key "$1" 2>/dev/null || true)"
    if [ -z "$start_target" ]; then
      break
    fi
    start_service_targets+=("$start_target")
    shift
  done
  START_UVICORN_ARGS=("$@")
  if [ "${#start_service_targets[@]}" -gt 0 ]; then
    start_watchdog_enabled=0
  fi
fi

if [ "$command" = "stop" ]; then
  stop_services_from_file || true
  stop_services_by_port || true
  stop_services_by_logs || true
  stop_watchdog_by_logs || true
  stop_multiprocessing_orphans || true
  exit 0
fi

if [ "$command" = "reload" ]; then
  info "Reloading all backend services"
  stop_services_from_file || true
  stop_services_by_port || true
  stop_services_by_logs || true
  stop_watchdog_by_logs || true
  stop_multiprocessing_orphans || true
  command="start"
fi

if [ "$command" = "restart" ]; then
  stop_services_from_file || true
  stop_services_by_port || true
  stop_services_by_logs || true
  stop_watchdog_by_logs || true
  stop_multiprocessing_orphans || true
  command="start"
fi

need_runtime_tools=1
case "$command" in
  api|broker_runner|account|orders|market_data|risk|strategy|optimizer|ai_model_ops|news|audit|sim|strategy_studio|strategy_spec|agents)
    if [ "${1:-}" = "status" ]; then
      need_runtime_tools=0
    fi
    ;;
  start)
    need_runtime_tools=1
    ;;
  main)
    need_runtime_tools=1
    ;;
  *)
    ;;
esac

if [ "$need_runtime_tools" -eq 1 ]; then
  ensure_python
  ensure_uvicorn
fi
select_base_env || true
if [ -n "$BASE_ENV_PATH" ]; then
  case "$BASE_ENV_SOURCE" in
    override)
      info "Using base environment override: $BASE_ENV_PATH"
      ;;
    default)
      info "Using base environment file: $BASE_ENV_PATH"
      ;;
    example)
      info "Using example base environment file: $BASE_ENV_PATH"
      ;;
  esac
else
  info "No base environment file detected"
fi

case "$command" in
  start)
    start_selected_services_in_background "${start_service_targets[@]}"
    if [ "${#pids[@]}" -gt 0 ]; then
      persist_pid_file
    fi
    if [ "$start_watchdog_enabled" -eq 1 ]; then
      start_watchdog
    fi
    info "All backend services are running. Press Ctrl+C to stop."
    monitor_services
    exit $?
    ;;
  main)
    start_main_services_in_background "$@"
    if [ "${#pids[@]}" -gt 0 ]; then
      persist_pid_file
    fi
    if [ "$start_watchdog_enabled" -eq 1 ]; then
      start_watchdog
    fi
    info "Selected backend services are running. Press Ctrl+C to stop."
    monitor_services
    exit $?
    ;;
  api|broker_runner|account|orders|market_data|risk|strategy|optimizer|ai_model_ops|news|audit|sim|strategy_studio|strategy_spec|agents)
    if [ "${1:-}" = "status" ]; then
      service_status "$command"
      exit $?
    fi
    if [ -n "$restart_single_service_target" ]; then
      if ! restart_single_service "$command"; then
        trap - EXIT INT TERM
        exit 1
      fi
      trap - EXIT INT TERM
      exit 0
    fi
    if [ "${1:-}" = "start" ]; then
      shift
    fi
    run_service "$command" foreground "$@"
    ;;
  market-data)
    run_service "market_data" foreground "$@"
    ;;
  strategy-service)
    run_service "strategy" foreground "$@"
    ;;
  ai-model-ops)
    run_service "ai_model_ops" foreground "$@"
    ;;
  audit-service)
    run_service "audit" foreground "$@"
    ;;
  strategy-studio-service|strategy-studio)
    run_service "strategy_studio" foreground "$@"
    ;;
  strategy-spec-service|strategy-spec)
    run_service "strategy_spec" foreground "$@"
    ;;
  agents|agents-service)
    run_service "agents" foreground "$@"
    ;;
  sim|simulation|sim-service|simulation-service)
    run_service "sim" foreground "$@"
    ;;
  *)
    echo "Unknown command: $command" >&2
    usage
    exit 1
    ;;
esac
