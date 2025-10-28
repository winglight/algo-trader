# 配置隔离方案：自动 localhost 替换

## 🎯 方案概述

采用**构建时自动替换**的方式实现本地开发和容器环境的配置隔离：
- **本地开发**：使用 `localhost` 地址
- **容器环境**：构建时自动将 `localhost` 替换为对应的容器服务名

## 🔄 替换映射规则

### 微服务地址 (带端口)
```bash
localhost:8000  → backend:8000           # 主程序后台
localhost:8100  → account-service:8100   # 账户服务
localhost:8101  → orders-service:8101    # 订单服务
localhost:8102  → market-data-service:8102  # 市场数据服务
localhost:8103  → risk-service:8103      # 风险服务
localhost:8104  → strategy-service:8104  # 策略服务
localhost:8105  → optimizer-service:8105 # 优化器服务
```

### 基础设施服务 (带端口)
```bash
localhost:6379  → redis:6379             # Redis
localhost:3306  → mariadb:3306           # MariaDB
localhost:4001  → ib-gateway:4001        # IB Gateway API
localhost:4002  → ib-gateway:4002        # IB Gateway TWS
```

### 特殊处理：IB Gateway 主机名
```bash
IB_GATEWAY_HOST=localhost → IB_GATEWAY_HOST=ib-gateway
```

## 📁 文件结构

```
├── .env                              # 本地环境配置 (使用 localhost)
├── config/
│   ├── account_service.env.example  # 账户服务配置示例
│   ├── orders_service.env.example   # 订单服务配置示例
│   └── ...                          # 其他服务配置示例
└── docker/
    ├── replace_localhost.sh         # 自动替换脚本
    ├── Dockerfile.base              # 基础 Dockerfile
    └── CONFIG_ISOLATION.md          # 本文档
```

## 🛠️ 实现方式

### 1. 替换脚本 (`docker/replace_localhost.sh`)
- 定义精确的替换规则
- 处理带端口的 localhost 地址
- 特殊处理 IB Gateway 主机名配置
- 支持多个配置文件

### 2. Dockerfile 集成 (`docker/Dockerfile.base`)
```dockerfile
# 复制本地配置文件
COPY .env ./
COPY config ./config

# 执行 localhost 替换
COPY docker/replace_localhost.sh ./
RUN chmod +x ./replace_localhost.sh && ./replace_localhost.sh
```

### 3. Docker Compose 优化
- 移除 `config` 目录的卷挂载
- 容器使用内部替换后的配置文件

## ✅ 方案优势

1. **极简维护**：只需维护一套配置文件
2. **零配置冲突**：容器内部配置完全独立
3. **高度自动化**：构建时自动处理，无需手动同步
4. **精确替换**：支持复杂的替换规则，避免误替换
5. **清晰明了**：本地用 localhost，容器用服务名

## 🚀 使用方法

### 本地开发
```bash
# 直接使用本地配置
python -m uvicorn server.application:create_app --factory
```

### 容器部署
```bash
# 构建时自动替换配置
docker-compose up --build
```

## 🔧 故障排除

### 检查替换结果
```bash
# 进入容器查看替换后的配置
docker exec -it <container_name> cat .env
docker exec -it <container_name> cat config/account_service.env
```

### 调试替换脚本
```bash
# 本地测试替换脚本
cd docker
./replace_localhost.sh
```

### 常见问题
1. **替换不生效**：检查文件路径和权限
2. **误替换**：检查替换规则的精确性
3. **服务连接失败**：确认容器服务名与 docker-compose.yml 一致

## 📝 维护说明

- 添加新服务时，更新 `replace_localhost.sh` 中的替换规则
- 修改服务端口时，同步更新替换映射
- 保持本地配置文件使用 `localhost` 地址