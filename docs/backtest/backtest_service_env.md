# 回测服务环境生成说明

## 1. 背景
- 回测服务依赖 MariaDB、Redis、JWT 密钥等环境变量来初始化 FastAPI 应用、任务状态发布器与工件持久化目录。
- 由于回测运行通常伴随大规模历史数据导入与高频写入，需与主交易系统的数据库、Redis、密钥等资源彻底隔离，避免互相污染或误删生产数据。
- 仓库提供 `config/backtest_service.env.example` 模板与自动化脚本，便于生成独立的 `.env.backtest-service` 文件后再结合部署环境调整。

## 2. 生成脚本
- 执行 `python scripts/generate_backtest_env.py`，默认写入 `config/backtest_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（例如 `--output ./deploy/.env.backtest`）。
  - `--overwrite`：目标文件已存在时需显式添加该参数才会覆盖，保护人工调优后的配置。
- 生成流程会优先读取 `config/backtest_service.env.example` 的默认值，再合并根目录 `.env` 与当前进程环境变量；共享的 `MARIADB_URL`、`MARIADB_POOL_*` 等字段通过 `_env_shared.load_shared_env_values()` 保留引号格式，最终调用 `BacktestAppSettings.from_env()` 验证兼容性，确保脚本输出与服务在运行时解析的配置一致。【F:scripts/generate_backtest_env.py†L1-L164】
- 若需为策略服务生成隔离配置，可运行 `python scripts/generate_strategy_env.py --output config/.env.strategy.backtest`，并在命令执行完后将回测专用的数据库与 Redis 地址写入 `.env.strategy.backtest`，保证策略服务访问到与回测一致的独立资源池。【F:scripts/generate_strategy_env.py†L1-L182】

## 3. 模板字段说明
- **数据库连接**：`MARIADB_URL`、`MARIADB_POOL_SIZE`、`MARIADB_MAX_OVERFLOW`、`MARIADB_POOL_RECYCLE`、`MARIADB_ECHO` 指向专属的分析型 MariaDB 集群，建议使用与主系统不同的端口、账号与库名。
- **Redis 与状态通道**：`BACKTEST_REDIS_URL`、`BACKTEST_REDIS_STATE_PREFIX` 指定独立的 Redis 库与消息前缀，避免覆盖实时交易状态。
- **鉴权与请求标识**：`BACKTEST_JWT_SECRET`、`BACKTEST_REQUEST_ID_HEADER` 控制回测 API 的认证令牌和日志追踪头，需与主程序使用的密钥区分开来。
- **文档与工件**：`BACKTEST_DOCS_URL`、`BACKTEST_OPENAPI_URL`、`BACKTEST_ARTIFACT_ROOT` 对应 FastAPI 文档路径与结果归档目录，可根据部署拓扑调整为独立域名或对象存储路径。

## 4. 启动前导入环境
- 生成 `.env` 后建议采用 `set -a` 方式导入所有变量，再启动 `uvicorn`：
  ```bash
  python scripts/generate_backtest_env.py --overwrite
  set -a
  source config/backtest_service.env
  set +a
  uvicorn backtest_service.application:create_app --factory --host 0.0.0.0 --port 8108
  ```
- 亦可在 systemd、Docker Compose 或 Kubernetes 中引用同一份环境文件，确保回测服务始终使用与主系统隔离的 Redis / MariaDB 与密钥。

