# FastAPI 主程序架构说明

本文档记录主程序（FastAPI 网关）的模块结构、生命周期管理以及核心路由，作为后续扩展 Account、Orders、Strategy 等服务时的参考基线。

## 1. 模块概览

主程序代码位于 `src/server`，按职责拆分为：

- `config.py`：定义 `AppSettings`，并提供 `load_app_settings()` 读取环境变量，支持应用名称、版本、调试模式、文档地址与 CORS 相关配置。
- `resources.py`：定义 `AppResources`，集中描述应用启动时需要注入的共享依赖（日志配置、Redis 管理器、数据库工厂、内部队列等）。
- `backfill_worker.py`：实现 `MarketDataBackfillWorker`，从回补队列消费任务并写入 `data/market-data`，自动刷新目录索引。
- `application.py`：实现 `create_app()` 工厂函数，绑定 FastAPI 生命周期事件，负责初始化日志、Redis、数据库与队列，并在停机时回收资源。
- `routes/health.py`：提供 `/health/live` 与 `/health/ready` 两个基础探针接口，用于容器存活与就绪检查。

## 2. 生命周期管理

`create_app()` 会注册自定义 `lifespan` 管理器，执行顺序如下：

1. 如果提供了 `LoggingConfig`，调用 `app_logging.setup.setup_logging()` 初始化模块日志，并注入到 `app.state.logger` 供路由或后台任务使用。
2. 如配置了 `RedisClientManager`，在启动时调用 `init_pool()` 完成连接测试，结果保存至 `app.state.redis_client`；停止阶段调用 `close()` 释放资源。
3. 如果 `AppResources.database_factory` 存在，则在启动阶段调用工厂函数创建数据库引擎，并挂载到 `app.state.database_engine`，停机时检测是否实现 `dispose()` 并异步调用释放连接。
4. 根据 `.env` 中的 `BACKFILL_QUEUE_NAME` 与 `QUEUE_*` 参数自动构建回补队列，并将队列映射写入 `app.state.queues`。停机时遍历调用
   `requeue_inflight()`，保证未确认的任务重新排队。
5. 若提供了 Market Data 服务地址并启用回补队列，则实例化 `MarketDataBackfillWorker`，在应用 `startup`/`shutdown` 钩子中自动启停，确保
   `/data/market/backfill` 任务能够落盘生成 Parquet 文件。

通过上述流程，可在一个位置集中处理依赖初始化，后续扩展路由或子模块时只需注入新的资源描述。

## 3. 健康检查路由

- `GET /health/live`：返回 `{ "status": "ok", "timestamp": ISO8601 }`，用于容器存活探针。
- `GET /health/ready`：返回 `{ "redis": bool, "database": bool, "queues": bool }`，表示 Redis、数据库、队列是否在启动阶段成功挂载，可直接用于 Kubernetes/Compose 的就绪检查。

## 4. CORS 与应用元信息

应用默认开启 CORS 中间件，允许所有来源、方法与请求头。生产环境可通过以下环境变量覆盖：

- `APP_CORS_ENABLED`：设置为 `false` 可关闭 CORS。
- `APP_CORS_ALLOW_ORIGINS`、`APP_CORS_ALLOW_METHODS`、`APP_CORS_ALLOW_HEADERS`：使用逗号分隔的列表分别指定允许的来源、HTTP 方法与请求头。

其他元信息（标题、版本号、OpenAPI 地址等）同样来自环境变量，参见 `.env.example`。

## 5. 后续扩展建议

- Account、Orders、Risk 等服务的路由应在各自模块中定义 `APIRouter` 并在 `routes/__init__.py` 中集中注册，保持路由装配的单一入口。
- 如果后续引入依赖注入容器或任务调度器，可在 `AppResources` 中新增字段，并在 `lifespan` 中统一处理初始化/销毁逻辑。
- WebSocket、后台任务、事件发布等高级能力同样建议通过 `AppResources` 注入，便于测试替换与多实例部署时的复用。

## 6. 容器化与运行

主程序提供了官方的容器化方案，便于在本地或 CI 环境中一键启动所有依赖：

1. 在项目根目录执行 `docker compose up -d --build`，Docker 会使用根目录的 `Dockerfile` 构建后端镜像，并启动 `backend`、`redis`、`mariadb` 三个服务。
2. 默认使用 `.env.example` 中的配置，可根据部署需求复制为 `.env` 并更新账号、密钥等敏感信息，再在 `docker-compose.yml` 中引用。
3. 日志与数据目录通过绑定挂载映射至宿主机的 `logs/` 与 `data/`，方便调试与持久化。MariaDB 会自动执行 `demo/db.sql` 初始化脚本以填充示例数据。
4. 启动成功后可通过 `http://localhost:8000/docs` 访问 FastAPI 文档，或使用 `/health/live`、`/health/ready` 进行容器探测。

通过 Compose 集成，可以在开发阶段快速联调 Redis、数据库与后端核心路由，也为后续扩展其他服务提供一致的部署模板。

