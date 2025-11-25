#!/bin/sh

# 精确的 localhost 替换脚本
# 用于在 Docker 构建或本地运行时将 localhost 替换为对应的容器服务名

set -eu

BASE_DIR=${1:-"."}
ENV_CONTAINER_NAME=${2:-".env.container"}

uname_s="$(uname -s 2>/dev/null || echo)"
if echo "$uname_s" | grep -qi "darwin"; then
  SED_INPLACE=(-i '')
else
  SED_INPLACE=(-i)
fi

echo "开始替换 localhost 配置... (base=${BASE_DIR})"

files_to_process="\
${BASE_DIR}/.env \
${BASE_DIR}/.env.example \
${BASE_DIR}/${ENV_CONTAINER_NAME} \
${BASE_DIR}/config/account_service.env \
${BASE_DIR}/config/orders_service.env \
${BASE_DIR}/config/market_data_service.env \
${BASE_DIR}/config/risk_service.env \
${BASE_DIR}/config/strategy_service.env \
${BASE_DIR}/config/optimizer_service.env"

for file in $files_to_process; do
  if [ -f "$file" ]; then
    echo "处理文件: $file"

    # 读取 .env（若存在），用于引用其他替换项
    if [ -f "${BASE_DIR}/.env" ]; then
      BASE_REDIS_URL=$(grep -E '^REDIS_URL=' "${BASE_DIR}/.env" | tail -n1 | cut -d'=' -f2-)
    fi

    # 微服务地址替换 (带端口)
    sed "${SED_INPLACE[@]}" 's|localhost:8000|backend:8000|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8100|account-service:8100|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8101|orders-service:8101|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8102|market-data-service:8102|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8103|risk-service:8103|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8104|strategy-service:8104|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:8105|optimizer-service:8105|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8000|backend:8000|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8100|account-service:8100|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8101|orders-service:8101|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8102|market-data-service:8102|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8103|risk-service:8103|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8104|strategy-service:8104|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:8105|optimizer-service:8105|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8000|backend:8000|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8100|account-service:8100|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8101|orders-service:8101|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8102|market-data-service:8102|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8103|risk-service:8103|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8104|strategy-service:8104|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:8105|optimizer-service:8105|g' "$file"

    # 基础设施服务替换 (带端口)
    sed "${SED_INPLACE[@]}" 's|localhost:6379|redis:6379|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:4001|ib-gateway:4001|g' "$file"
    sed "${SED_INPLACE[@]}" 's|localhost:4002|ib-gateway:4002|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:6379|redis:6379|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:4001|ib-gateway:4001|g' "$file"
    sed "${SED_INPLACE[@]}" 's|127.0.0.1:4002|ib-gateway:4002|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:6379|redis:6379|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:4001|ib-gateway:4001|g' "$file"
    sed "${SED_INPLACE[@]}" 's|192.168.50.70:4002|ib-gateway:4002|g' "$file"

    # 特殊处理：IB Gateway 主机名 (不带端口)
    sed "${SED_INPLACE[@]}" 's|IB_GATEWAY_HOST=localhost|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sed "${SED_INPLACE[@]}" 's|IB_GATEWAY_HOST=127.0.0.1|IB_GATEWAY_HOST=ib-gateway|g' "$file"
    sed "${SED_INPLACE[@]}" 's|IB_GATEWAY_HOST=192.168.50.70|IB_GATEWAY_HOST=ib-gateway|g' "$file"

    sed "${SED_INPLACE[@]}" '/^MARIADB_URL=/ s|localhost:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" '/^MARIADB_URL=/ s|127.0.0.1:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" '/^MARIADB_URL=/ s|192.168.50.70:3306|mariadb:3306|g' "$file"
    sed "${SED_INPLACE[@]}" '/^REDIS_URL=/ s|localhost:6379|redis:6379|g' "$file"
    sed "${SED_INPLACE[@]}" '/^REDIS_URL=/ s|127.0.0.1:6379|redis:6379|g' "$file"
    sed "${SED_INPLACE[@]}" '/^REDIS_URL=/ s|192.168.50.70:6379|redis:6379|g' "$file"
    sed -E "${SED_INPLACE[@]}" '/^REDIS_URL=/ s|^REDIS_URL=rediss?://[^@]*@|REDIS_URL=redis://|' "$file"

    sed "${SED_INPLACE[@]}" 's|^ACCOUNT_SERVICE_REGISTRY_HOST=.*|ACCOUNT_SERVICE_REGISTRY_HOST=account-service|g' "$file"
    sed "${SED_INPLACE[@]}" 's|^ORDERS_SERVICE_REGISTRY_HOST=.*|ORDERS_SERVICE_REGISTRY_HOST=orders-service|g' "$file"
    sed "${SED_INPLACE[@]}" 's|^MARKET_DATA_SERVICE_REGISTRY_HOST=.*|MARKET_DATA_SERVICE_REGISTRY_HOST=market-data-service|g' "$file"
    sed "${SED_INPLACE[@]}" 's|^RISK_SERVICE_REGISTRY_HOST=.*|RISK_SERVICE_REGISTRY_HOST=risk-service|g' "$file"
    sed "${SED_INPLACE[@]}" 's|^STRATEGY_SERVICE_REGISTRY_HOST=.*|STRATEGY_SERVICE_REGISTRY_HOST=strategy-service|g' "$file"

    echo "  完成替换: $file"
  else
    echo "文件不存在，跳过: $file"
  fi
done

find "$BASE_DIR/config" -type f -name "*''" -delete 2>/dev/null || true
echo "localhost 替换完成！"