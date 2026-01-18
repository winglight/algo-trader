# Optimizer 服务 IB 配置与环境生成说明

## 1. 背景
- Optimizer 服务需要一组 `OPTIMIZER_*` 环境变量来配置 FastAPI 元数据、任务队列调度与进度推送频道。
- 为保持与 Account / Orders / Market Data / Risk / Strategy 服务一致的运维体验，仓库提供自动化脚本生成 `.env.optimizer` 模板，减少手工同步 Redis、队列与 IB 连接配置的成本。
- 脚本输出与 `config/optimizer_service.env.example` 保持同步，可在生成后按部署目标调整具体数值。

## 2. 生成脚本
- 执行 `python scripts/env/generate_optimizer_env.py`，默认写入 `config/optimizer_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（例如 `--output ./deploy/.env.optimizer`）。
  - `--overwrite`：目标文件已存在时需显式添加该参数才会覆盖，避免误删调优后的配置。
- 生成脚本会先解析根目录 `.env.example` 与 `config/optimizer_service.env.example`，再叠加本地 `.env` 与进程环境变量，通过 `load_shared_env_values()`、`load_optimizer_example_defaults()`、`apply_root_env_overrides()` 等助手函数生成最终配置，确保 CLI 输出与运行时默认值一致。【F:scripts/env/generate_optimizer_env.py†L16-L185】

## 3. 模板字段说明
- **FastAPI 元数据**：`OPTIMIZER_APP_NAME`、`OPTIMIZER_APP_VERSION`、`OPTIMIZER_DOCS_URL` 等控制服务标题、版本与 OpenAPI 地址；默认值来源于 `config/optimizer_service.env.example` 与 `.env.example`，`load_optimizer_example_defaults()` 在 FastAPI 应用初始化时重用同一套模板。【F:src/optimizer_service/config.py†L17-L182】【F:src/optimizer_service/application.py†L32-L108】
- **跨域设置**：`OPTIMIZER_CORS_ENABLED` 及 `OPTIMIZER_CORS_ALLOW_*` 控制前端访问策略，默认放开（`*`），如部署在生产环境需替换为受限域名。
- **任务队列**：`OPTIMIZER_QUEUE_NAME`、`OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT`、`OPTIMIZER_QUEUE_MAX_ATTEMPTS` 等定义优化任务的排队与重试策略，可结合 `QUEUE_*` 全局变量统一调整；默认值与 `.env.example` 的 `QUEUE_VISIBILITY_TIMEOUT=30`、`QUEUE_MAX_ATTEMPTS=5` 等字段匹配，便于快速校验生成结果。
- **进度推送**：`OPTIMIZER_PROGRESS_CHANNEL`、`OPTIMIZER_RESULT_CHANNEL`、`OPTIMIZER_PUBLISH_PROGRESS`、`OPTIMIZER_PUBLISH_RESULTS` 控制 Redis 推送频道与是否发布进度/结果，需与主程序及前端保持一致。
- **工作线程**：`OPTIMIZER_WORKER_CONCURRENCY`、`OPTIMIZER_WORKER_POLL_INTERVAL` 决定后台消费并发与轮询间隔，可根据 CPU/任务规模调优。
- **行情数据源**：`OPTIMIZER_MARKET_DATA_ROOT` 指向 Parquet 行情目录根路径，`OPTIMIZER_MARKET_DATA_DOM_SUBDIR` 指定 DOM 数据子目录名称，`OPTIMIZER_MARKET_DATA_MIN_POINTS` 控制加载回测数据时的最小样本数，需与市场数据服务落盘路径保持一致。
- **共享配置**：`REDIS_URL` 提供队列与推送所需的 Redis 入口；脚本同时写入 `IB_*` 字段，便于后续在优化策略中需要直接访问 IB 网关时复用连接信息（详见《IB Connection Manager 指引》《IB 服务客户端模板说明》）。若 `.env` 未设置这些值，将自动落回 `.env.example` 中的 `REDIS_URL=redis://127.0.0.1:6379/0`、`IB_GATEWAY_HOST=127.0.0.1` 等示例配置。

## 4. 部署建议
- 多环境部署时，可在执行脚本前通过 `.env` 预设 `OPTIMIZER_PROGRESS_CHANNEL` 等字段，引入如 `prod.optimizer.progress` 的前缀隔离消息通道。
- 若 Optimizer 服务与主程序共用 Redis，可通过 `REDIS_URL` 确保两侧一致；如需独立 Redis，建议在模板生成后立即修改并纳入部署仓库的保密配置。
- 调整队列重试策略时，同步考虑 `QUEUE_*` 全局变量与服务专属的 `OPTIMIZER_QUEUE_*` 覆盖关系，避免实际超时与预期不符。
- 建议将生成的 `.env.optimizer` 纳入部署脚本（如 systemd、Docker Compose、Kubernetes Secret），并与其它服务 `.env` 文件统一维护，防止遗漏 IB/Redis 连接信息。
