# Docker 容器部署指南

本文档详细说明了算法交易系统的 Docker 容器化部署过程、配置准备和服务依赖关系。

## 📋 目录

- [系统架构](#系统架构)
- [前置要求](#前置要求)
- [配置文件准备](#配置文件准备)
- [外部依赖服务](#外部依赖服务)
- [部署步骤](#部署步骤)
- [服务说明](#服务说明)
- [网络配置](#网络配置)
- [故障排除](#故障排除)

## 🏗️ 系统架构

本系统采用微服务架构，包含以下核心服务：

```
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│   Frontend      │    │   Account       │    │   Orders        │
│   (React)       │    │   Service       │    │   Service       │
│   Port: 3000    │    │   Port: 8100    │    │   Port: 8101    │
└─────────────────┘    └─────────────────┘    └─────────────────┘
         │                       │                       │
         └───────────────────────┼───────────────────────┘
                                 │
┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
│  Market Data    │    │   Risk          │    │   Strategy      │
│  Service        │    │   Service       │    │   Service       │
│  Port: 8102     │    │   Port: 8103    │    │   Port: 8104    │
└─────────────────┘    └─────────────────┘    └─────────────────┘
         │                       │                       │
         └───────────────────────┼───────────────────────┘
                                 │
         ┌─────────────────┐    ┌─────────────────┐
         │   Optimizer     │    │   External      │
         │   Service       │    │   Dependencies  │
         │   Port: 8105    │    │                 │
         └─────────────────┘    └─────────────────┘
                                 │
                    ┌─────────────────────────────┐
                    │  MariaDB + Redis + IB Gateway │
                    └─────────────────────────────┘
```

## 🔧 前置要求

### 软件要求
- Docker Engine 20.10+
- Docker Compose 2.0+
- 至少 4GB 可用内存
- 至少 10GB 可用磁盘空间

### 网络要求
- 确保以下端口未被占用：
  - `3000`: Frontend
  - `8100-8105`: 后端微服务
  - `3306`: MariaDB (外部)
  - `6379`: Redis (外部)
  - `4001-4002`: IB Gateway (外部)

## ⚙️ 配置文件准备

### 1. 环境变量配置

#### 主配置文件 `.env`
```bash
# 复制示例配置文件
cp ../.env.example .env

# 编辑配置文件
vim .env
```

**重要配置项说明：**

```bash
# 服务间通信 URL (使用 Docker 服务名)
ACCOUNT_SERVICE_URL=http://account-service:8100
ORDERS_SERVICE_URL=http://orders-service:8101
MARKET_DATA_SERVICE_URL=http://market-data-service:8102
RISK_SERVICE_URL=http://risk-service:8103
STRATEGY_SERVICE_URL=http://strategy-service:8104
OPTIMIZER_SERVICE_URL=http://optimizer-service:8105

# 数据库连接 (使用外部服务)
MARIADB_URL=mysql://algo_trader:your_password@mariadb:3306/algo_trader
REDIS_URL=redis://:your_redis_password@redis:6379/0

# IB Gateway 连接
IB_GATEWAY_HOST=ib-gateway
IB_GATEWAY_PORT=4001

# CORS 配置
APP_CORS_ALLOW_ORIGINS=http://localhost:3000,http://frontend:3000
```

#### 各服务专用配置文件

每个服务都有独立的配置文件，位于 `config/` 目录：

- `config/account.env` - 账户服务配置
- `config/orders_service.env` - 订单服务配置  
- `config/market_data_service.env` - 市场数据服务配置
- `config/risk_service.env` - 风险管理服务配置
- `config/strategy_service.env` - 策略服务配置
- `config/optimizer_service.env` - 优化器服务配置

**配置文件模板：**
```bash
# 服务注册中心
SERVICE_REGISTRY_HOST="redis"
SERVICE_REGISTRY_PORT=6379

# 数据库连接
REDIS_URL=redis://:password@redis:6379/0
MARIADB_URL=mysql://user:password@mariadb:3306/database

# IB Gateway 连接
IB_GATEWAY_HOST=ib-gateway
IB_GATEWAY_PORT=4001

# 服务间调用 URL
ORDERS_BASE_URL=http://orders-service:8101
MARKET_DATA_BASE_URL=http://market-data-service:8102
```

### 2. Docker Compose 配置

`docker-compose.yml` 文件定义了所有服务的容器配置：

```yaml
services:
  frontend:
    build:
      context: ..
      dockerfile: docker/Dockerfile
    env_file: .env
    ports:
      - "3000:3000"
    depends_on:
      - account-service
      - orders-service
      # ... 其他服务

  account-service:
    build:
      context: ..
      dockerfile: docker/Dockerfile.account
    env_file: config/account.env
    ports:
      - "8100:8100"
    depends_on:
      - redis
      - mariadb
      - ib-gateway
```

## 🗄️ 外部依赖服务

本系统依赖以下外部服务，需要在启动应用服务前确保这些服务正在运行：

### 1. MariaDB 数据库
```bash
# 启动 MariaDB 容器
docker run -d \
  --name mariadb \
  --network algo-trader_default \
  -e MYSQL_ROOT_PASSWORD=your_root_password \
  -e MYSQL_DATABASE=algo_trader \
  -e MYSQL_USER=algo_trader \
  -e MYSQL_PASSWORD=your_password \
  -p 3306:3306 \
  -v mariadb_data:/var/lib/mysql \
  mariadb:10.6

# 初始化数据库
docker exec -i mariadb mysql -u algo_trader -p algo_trader < ../data/mariadb_init.sql
```

### 2. Redis 缓存
```bash
# 启动 Redis 容器
docker run -d \
  --name redis \
  --network algo-trader_default \
  -p 6379:6379 \
  -v redis_data:/data \
  redis:7-alpine redis-server --requirepass your_redis_password
```

### 3. IB Gateway
```bash
# 启动 IB Gateway 容器
docker run -d \
  --name ib-gateway \
  --network algo-trader_default \
  -p 4001:4001 \
  -p 4002:4002 \
  -e TWS_USERID=your_ib_username \
  -e TWS_PASSWORD=your_ib_password \
  -e TRADING_MODE=paper \
  waytrade/ib-gateway:latest
```

## 🚀 部署步骤

### 1. 准备工作
```bash
# 克隆项目
git clone <repository-url>
cd algo-trader/docker

# 创建 Docker 网络
docker network create algo-trader_default

# 创建数据卷
docker volume create mariadb_data
docker volume create redis_data
```

### 2. 配置环境
```bash
# 复制并编辑主配置文件
cp ../.env.example .env
vim .env

# 检查各服务配置文件
ls -la config/
```

### 3. 启动外部依赖
```bash
# 启动数据库和缓存服务
docker compose up -d mariadb redis ib-gateway

# 等待服务启动完成
sleep 30

# 验证服务状态
docker compose ps
```

### 4. 启动应用服务
```bash
# 构建并启动所有服务
docker compose up -d

# 查看服务状态
docker compose ps

# 查看服务日志
docker compose logs -f
```

### 5. 验证部署
```bash
# 检查服务健康状态
curl http://localhost:8100/health  # Account Service
curl http://localhost:8101/health  # Orders Service
curl http://localhost:8102/health  # Market Data Service
curl http://localhost:8103/health  # Risk Service
curl http://localhost:8104/health  # Strategy Service
curl http://localhost:8105/health  # Optimizer Service

# 访问前端应用
open http://localhost:3000
```

## 📦 服务说明

### Frontend (React 应用)
- **端口**: 3000
- **功能**: 用户界面，交易面板，数据可视化
- **依赖**: 所有后端服务
- **配置文件**: `.env`

### Account Service (账户服务)
- **端口**: 8100  
- **功能**: 账户管理，资金管理，持仓管理
- **依赖**: MariaDB, Redis, IB Gateway
- **配置文件**: `config/account.env`

### Orders Service (订单服务)
- **端口**: 8101
- **功能**: 订单管理，交易执行，订单状态跟踪
- **依赖**: MariaDB, Redis, IB Gateway
- **配置文件**: `config/orders_service.env`

### Market Data Service (市场数据服务)
- **端口**: 8102
- **功能**: 实时行情，历史数据，数据订阅
- **依赖**: Redis, IB Gateway
- **配置文件**: `config/market_data_service.env`

### Risk Service (风险管理服务)
- **端口**: 8103
- **功能**: 风险控制，仓位管理，风险指标计算
- **依赖**: MariaDB, Redis, Orders Service, Market Data Service
- **配置文件**: `config/risk_service.env`

### Strategy Service (策略服务)
- **端口**: 8104
- **功能**: 策略执行，信号生成，策略管理
- **依赖**: MariaDB, Redis, Orders Service
- **配置文件**: `config/strategy_service.env`

### Optimizer Service (优化器服务)
- **端口**: 8105
- **功能**: 策略优化，参数调优，回测分析
- **依赖**: MariaDB, Redis
- **配置文件**: `config/optimizer_service.env`

## 🌐 网络配置

### Docker 网络
- **网络名称**: `algo-trader_default`
- **类型**: bridge
- **用途**: 服务间通信

### 服务发现
服务间通过 Docker 内部 DNS 进行通信：
- `account-service:8100`
- `orders-service:8101`
- `market-data-service:8102`
- `risk-service:8103`
- `strategy-service:8104`
- `optimizer-service:8105`
- `mariadb:3306`
- `redis:6379`
- `ib-gateway:4001`

### 端口映射
```
Host Port -> Container Port
3000      -> 3000  (Frontend)
8100      -> 8100  (Account Service)
8101      -> 8101  (Orders Service)
8102      -> 8102  (Market Data Service)
8103      -> 8103  (Risk Service)
8104      -> 8104  (Strategy Service)
8105      -> 8105  (Optimizer Service)
3306      -> 3306  (MariaDB)
6379      -> 6379  (Redis)
4001      -> 4001  (IB Gateway)
```

## 🔧 故障排除

### 常见问题

#### 1. 服务启动失败
```bash
# 查看服务日志
docker compose logs service-name

# 检查配置文件
cat config/service.env

# 重启服务
docker compose restart service-name
```

#### 2. 数据库连接失败
```bash
# 检查 MariaDB 状态
docker compose ps mariadb

# 测试数据库连接
docker exec -it mariadb mysql -u algo_trader -p

# 检查网络连接
docker exec -it account-service ping mariadb
```

#### 3. Redis 连接失败
```bash
# 检查 Redis 状态
docker compose ps redis

# 测试 Redis 连接
docker exec -it redis redis-cli -a your_password ping

# 检查网络连接
docker exec -it account-service ping redis
```

#### 4. IB Gateway 连接失败
```bash
# 检查 IB Gateway 状态
docker compose ps ib-gateway

# 查看 IB Gateway 日志
docker compose logs ib-gateway

# 检查网络连接
docker exec -it orders-service telnet ib-gateway 4001
```

### 日志查看
```bash
# 查看所有服务日志
docker compose logs

# 查看特定服务日志
docker compose logs -f service-name

# 查看最近的日志
docker compose logs --tail=100 service-name
```

### 性能监控
```bash
# 查看容器资源使用情况
docker stats

# 查看服务健康状态
docker compose ps

# 查看网络连接
docker network ls
docker network inspect algo-trader_default
```

### 数据备份
```bash
# 备份 MariaDB 数据
docker exec mariadb mysqldump -u algo_trader -p algo_trader > backup.sql

# 备份 Redis 数据
docker exec redis redis-cli -a your_password --rdb /data/dump.rdb
```

## 📝 维护操作

### 更新服务
```bash
# 重新构建并启动服务
docker compose up -d --build service-name

# 更新所有服务
docker compose up -d --build
```

### 清理资源
```bash
# 停止所有服务
docker compose down

# 清理未使用的镜像
docker image prune

# 清理未使用的卷
docker volume prune
```

### 扩展服务
```bash
# 扩展特定服务实例数量
docker compose up -d --scale orders-service=3
```

---

## 📞 支持

如果在部署过程中遇到问题，请：

1. 检查本文档的故障排除部分
2. 查看服务日志获取详细错误信息
3. 确认所有配置文件格式正确
4. 验证外部依赖服务状态

更多技术文档请参考项目的 `docs/` 目录。