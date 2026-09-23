#!/usr/bin/env sh

# 精确的 localhost 替换脚本
# 用于在 Docker 构建或本地运行时将 localhost 替换为对应的容器服务名

set -eu

BASE_DIR=${1:-"."}
ENV_CONTAINER_NAME=${2:-".env.container"}

uname_s="$(uname -s 2>/dev/null || echo)"
is_darwin=0
if echo "$uname_s" | grep -qi "darwin"; then
  is_darwin=1
fi

# 统一封装跨平台 sed -i 行为
sedi() {
  if [ "$is_darwin" -eq 1 ]; then
    sed -i '' "$@"
  else
    sed -i "$@"
  fi
}

echo "开始替换 localhost 配置... (base=${BASE_DIR})"

files_to_process="\
${BASE_DIR}/.env \
${BASE_DIR}/.env.example \
${BASE_DIR}/${ENV_CONTAINER_NAME} \
${BASE_DIR}/config/account_service.env \
${BASE_DIR}/config/orders_service.env \
${BASE_DIR}/config/market_data_service.env \
${BASE_DIR}/config/risk_service.env \
${BASE_DIR}/config/sim_service.env \
${BASE_DIR}/config/strategy_service.env \
${BASE_DIR}/config/audit_service.env \
${BASE_DIR}/config/strategy_spec_service.env \
${BASE_DIR}/config/optimizer_service.env \
"

for file in $files_to_process; do
  if [ -f "$file" ]; then
    target_file="$file"
    candidate_file="$(mktemp "${TMPDIR:-/tmp}/ati-replace-localhost.XXXXXX")"
    cp "$target_file" "$candidate_file"
    file="$candidate_file"
    echo "处理文件: $target_file"

    # 读取 .env（若存在），用于引用其他替换项
    if [ -f "${BASE_DIR}/.env" ]; then
      BASE_REDIS_URL=$(grep -E '^REDIS_URL=' "${BASE_DIR}/.env" | tail -n1 | cut -d'=' -f2-)
    fi

    # 微服务地址替换 (带端口)
    sedi 's|http://localhost:8000|http://backend:8000|g' "$file"
    sedi 's|http://localhost:8100|http://account-service:8100|g' "$file"
    sedi 's|http://localhost:8101|http://orders-service:8101|g' "$file"
    sedi 's|http://localhost:8102|http://market-data-service:8102|g' "$file"
    sedi 's|http://localhost:8103|http://risk-service:8103|g' "$file"
    sedi 's|http://localhost:8104|http://strategy-service:8104|g' "$file"
    sedi 's|http://localhost:8105|http://optimizer-service:8105|g' "$file"
    sedi 's|http://localhost:8111|http://simulation-service:8111|g' "$file"
    sedi 's|localhost:8000|backend:8000|g' "$file"
    sedi 's|localhost:8100|account-service:8100|g' "$file"
    sedi 's|localhost:8101|orders-service:8101|g' "$file"
    sedi 's|localhost:8102|market-data-service:8102|g' "$file"
    sedi 's|localhost:8103|risk-service:8103|g' "$file"
    sedi 's|localhost:8104|strategy-service:8104|g' "$file"
    sedi 's|localhost:8105|optimizer-service:8105|g' "$file"
    sedi 's|localhost:8111|simulation-service:8111|g' "$file"
    sedi 's|http://127.0.0.1:8000|http://backend:8000|g' "$file"
    sedi 's|http://127.0.0.1:8100|http://account-service:8100|g' "$file"
    sedi 's|http://127.0.0.1:8101|http://orders-service:8101|g' "$file"
    sedi 's|http://127.0.0.1:8102|http://market-data-service:8102|g' "$file"
    sedi 's|http://127.0.0.1:8103|http://risk-service:8103|g' "$file"
    sedi 's|http://127.0.0.1:8104|http://strategy-service:8104|g' "$file"
    sedi 's|http://127.0.0.1:8105|http://optimizer-service:8105|g' "$file"
    sedi 's|http://127.0.0.1:8111|http://simulation-service:8111|g' "$file"
    sedi 's|127.0.0.1:8000|backend:8000|g' "$file"
    sedi 's|127.0.0.1:8100|account-service:8100|g' "$file"
    sedi 's|127.0.0.1:8101|orders-service:8101|g' "$file"
    sedi 's|127.0.0.1:8102|market-data-service:8102|g' "$file"
    sedi 's|127.0.0.1:8103|risk-service:8103|g' "$file"
    sedi 's|127.0.0.1:8104|strategy-service:8104|g' "$file"
    sedi 's|127.0.0.1:8105|optimizer-service:8105|g' "$file"
    sedi 's|127.0.0.1:8111|simulation-service:8111|g' "$file"
    sedi 's|192.168.50.70:8000|backend:8000|g' "$file"
    sedi 's|192.168.50.70:8100|account-service:8100|g' "$file"
    sedi 's|192.168.50.70:8101|orders-service:8101|g' "$file"
    sedi 's|192.168.50.70:8102|market-data-service:8102|g' "$file"
    sedi 's|192.168.50.70:8103|risk-service:8103|g' "$file"
    sedi 's|192.168.50.70:8104|strategy-service:8104|g' "$file"
    sedi 's|192.168.50.70:8105|optimizer-service:8105|g' "$file"
    sedi 's|192.168.50.70:8111|simulation-service:8111|g' "$file"

    # 基础设施服务替换 (带端口)
    sedi 's|localhost:6379|redis:6379|g' "$file"
    sedi 's|localhost:3306|mariadb:3306|g' "$file"
    sedi 's|localhost:4001|ib-gateway:4001|g' "$file"
    sedi 's|localhost:4002|ib-gateway:4002|g' "$file"
    sedi 's|host.docker.internal:6379|redis:6379|g' "$file"
    sedi 's|host.docker.internal:3306|mariadb:3306|g' "$file"
    sedi 's|host.docker.internal:4001|ib-gateway:4001|g' "$file"
    sedi 's|host.docker.internal:4002|ib-gateway:4002|g' "$file"
    sedi 's|127.0.0.1:6379|redis:6379|g' "$file"
    sedi 's|127.0.0.1:3306|mariadb:3306|g' "$file"
    sedi 's|127.0.0.1:4001|ib-gateway:4001|g' "$file"
    sedi 's|127.0.0.1:4002|ib-gateway:4002|g' "$file"
    sedi 's|192.168.50.70:6379|redis:6379|g' "$file"
    sedi 's|192.168.50.70:3306|mariadb:3306|g' "$file"
    sedi 's|192.168.50.70:4001|ib-gateway:4001|g' "$file"
    sedi 's|192.168.50.70:4002|ib-gateway:4002|g' "$file"

    # 特殊处理：IB Gateway 主机名 (不带端口)
    sedi 's|IB_GATEWAY_HOST=localhost|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST=127.0.0.1|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST="localhost"|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST="127.0.0.1"|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST=host.docker.internal|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST="host.docker.internal"|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sedi 's|IB_GATEWAY_HOST=192.168.50.70|IB_GATEWAY_HOST=ib-gateway|g' "$file"

    sedi '/^MARIADB_URL=/ s|localhost:3306|mariadb:3306|g' "$file"
    sedi '/^MARIADB_URL=/ s|127.0.0.1:3306|mariadb:3306|g' "$file"
    sedi '/^MARIADB_URL=/ s|host.docker.internal:3306|mariadb:3306|g' "$file"
    sedi '/^MARIADB_URL=/ s|192.168.50.70:3306|mariadb:3306|g' "$file"
    sedi '/^REDIS_URL=/ s|localhost:6379|redis:6379|g' "$file"
    sedi '/^REDIS_URL=/ s|127.0.0.1:6379|redis:6379|g' "$file"
    sedi '/^REDIS_URL=/ s|host.docker.internal:6379|redis:6379|g' "$file"
    sedi '/^REDIS_URL=/ s|192.168.50.70:6379|redis:6379|g' "$file"

    sedi 's|^ACCOUNT_SERVICE_REGISTRY_HOST=.*|ACCOUNT_SERVICE_REGISTRY_HOST=account-service|g' "$file"
    sedi 's|^ORDERS_SERVICE_REGISTRY_HOST=.*|ORDERS_SERVICE_REGISTRY_HOST=orders-service|g' "$file"
    sedi 's|^MARKET_DATA_SERVICE_REGISTRY_HOST=.*|MARKET_DATA_SERVICE_REGISTRY_HOST=market-data-service|g' "$file"
    sedi 's|^RISK_SERVICE_REGISTRY_HOST=.*|RISK_SERVICE_REGISTRY_HOST=risk-service|g' "$file"
    sedi 's|^STRATEGY_SERVICE_REGISTRY_HOST=.*|STRATEGY_SERVICE_REGISTRY_HOST=strategy-service|g' "$file"
    sedi 's|^AUDIT_SERVICE_REGISTRY_HOST=.*|AUDIT_SERVICE_REGISTRY_HOST=audit-service|g' "$file"
    sedi 's|^SIM_SERVICE_REGISTRY_HOST=.*|SIM_SERVICE_REGISTRY_HOST=algo-trader-sim|g' "$file"
    sedi 's|^STRATEGY_SPEC_SERVICE_REGISTRY_HOST=.*|STRATEGY_SPEC_SERVICE_REGISTRY_HOST=strategy-spec-service|g' "$file"

    # Cloud endpoints are code-owned and cannot be overridden by environment.
    sedi '/^ATI_CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^ATI_CLOUD_GATEWAY_INTERNAL_URL=/d' "$file"
    sedi '/^CLOUD_GATEWAY_INTERNAL_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_CLOUD_GATEWAY_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_STUDIO_BASE_URL=/d' "$file"
    sedi '/^STRATEGY_SPEC_CLOUD_BASE_URL=/d' "$file"

    if cmp -s "$target_file" "$candidate_file"; then
      echo "  无需替换: $target_file"
    else
      cp "$candidate_file" "$target_file"
      echo "  完成替换: $target_file"
    fi
    rm -f "$candidate_file"
  else
    echo "文件不存在，跳过: $file"
  fi
done
echo "localhost 替换完成！"
