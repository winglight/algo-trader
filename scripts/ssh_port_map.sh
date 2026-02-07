#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
用法: scripts/ssh_port_map.sh <start|stop>

说明:
- 通过 ssh 将 VPS 端口映射到本机: 4001、4002、8000、5731、7800
- start: 启动映射，并自动关闭之前的映射和连接
- stop: 关闭当前映射

可选环境变量:
- SSH_OPTS: 额外的 ssh 连接参数，例如 "-i ~/.ssh/id_rsa"
USAGE
}

ensure_ssh() {
  if ! command -v ssh >/dev/null 2>&1; then
    echo "ssh 未找到，请先安装 openssh" >&2
    exit 1
  fi
}

USER_HOST="ubuntu@147.135.37.200"
PORTS=(4003 4004 8000 5173 7800 3306 6379 5901)
PIDFILE="${HOME}/.ssh/portmap_147.135.37.200.pid"

kill_pids() {
  local pids="$1"
  if [ -n "${pids}" ]; then
    for pid in ${pids}; do
      if ! kill -TERM "${pid}" 2>/dev/null; then
        sudo -n kill -TERM "${pid}" 2>/dev/null || true
      fi
    done
    sleep 1
    for pid in ${pids}; do
      if kill -0 "${pid}" 2>/dev/null; then
        kill -KILL "${pid}" 2>/dev/null || sudo -n kill -KILL "${pid}" 2>/dev/null || true
      fi
    done
  fi
}

kill_existing() {
  if [ -f "${PIDFILE}" ]; then
    pids=$(cat "${PIDFILE}" || true)
    kill_pids "${pids}"
    rm -f "${PIDFILE}" || true
  fi

  if pids=$(pgrep -f "ssh .*${USER_HOST}.* -N .* -L"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .*${USER_HOST}.* -N .* -R"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .*${USER_HOST}.* -L"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .*${USER_HOST}.* -R"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .* -N .* -L .* ${USER_HOST}"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .* -L .* ${USER_HOST}"); then
    kill_pids "${pids}"
  fi
  if pids=$(pgrep -f "ssh .* -R .* ${USER_HOST}"); then
    kill_pids "${pids}"
  fi
}

free_ports() {
  for p in "${PORTS[@]}"; do
    if command -v lsof >/dev/null 2>&1; then
      pids=$(lsof -n -iTCP:"${p}" -sTCP:LISTEN -Fp 2>/dev/null | sed -n 's/^p//p' | sort -u | tr '\n' ' ' || true)
      if [ -n "${pids}" ]; then
        echo "释放端口 ${p}，杀进程: ${pids}"
        kill_pids "${pids}"
      fi
    fi
  done
}

free_ports_ssh() {
  for p in "${PORTS[@]}"; do
    if command -v lsof >/dev/null 2>&1; then
      pids=$(lsof -n -iTCP:"${p}" -sTCP:LISTEN -Fp -a -c ssh 2>/dev/null | sed -n 's/^p//p' | sort -u | tr '\n' ' ' || true)
      if [ -n "${pids}" ]; then
        kill_pids "${pids}"
      fi
    fi
  done
}

build_l_opts() {
  local opts=()
  for p in "${PORTS[@]}"; do
    opts+=("-L" "${p}:localhost:${p}")
  done
  echo "${opts[@]}"
}

start_map() {
  ensure_ssh
  echo "关闭旧映射..."
  kill_existing
  echo "释放本地端口..."
  free_ports
  l_opts=$(build_l_opts)
  echo "启动端口映射到 ${USER_HOST}..."
  set +e
  ssh -fN -T \
    -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=60 \
    -o ServerAliveCountMax=3 \
    ${SSH_OPTS:-} \
    ${l_opts} \
    "${USER_HOST}"
  rc=$?
  set -e
  if [ $rc -ne 0 ]; then
    echo "首次启动失败，尝试再次释放端口并重试..."
    free_ports
    echo "重试启动端口映射..."
    set +e
    ssh -fN -T \
      -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=60 \
      -o ServerAliveCountMax=3 \
      ${SSH_OPTS:-} \
      ${l_opts} \
      "${USER_HOST}"
    rc=$?
    set -e
    if [ $rc -ne 0 ]; then
      echo "端口映射启动失败，ssh 返回码: $rc" >&2
      exit $rc
    fi
  fi

  sleep 0.5
  if pids=$(pgrep -f "ssh .* -L .* ${USER_HOST}"); then
    echo "${pids}" > "${PIDFILE}"
    echo "端口映射已启动: ${USER_HOST}，PIDs: ${pids}"
  elif pids=$(pgrep -f "ssh .*${USER_HOST}.* -L"); then
    echo "${pids}" > "${PIDFILE}"
    echo "端口映射已启动: ${USER_HOST}，PIDs: ${pids}"
  else
    echo "端口映射已启动，但暂未捕获到进程记录（可能由系统隐藏命令行导致）" >&2
  fi
}

stop_map() {
  kill_existing
  free_ports_ssh
  echo "端口映射已停止"
}

command="${1:-}"
if [ -z "${command}" ]; then
  usage
  exit 1
fi

case "${command}" in
  start)
    start_map
    ;;
  stop)
    stop_map
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "未知命令: ${command}" >&2
    usage
    exit 1
    ;;
esac