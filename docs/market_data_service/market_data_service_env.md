# Market Data 服务 IB 配置与环境生成说明

## 1. 背景
- Market Data 服务在运行时需要一组环境变量来驱动 FastAPI 元数据、行情订阅默认值以及 IB 网关连接参数。
- 为与 Account / Orders 等服务保持一致，仓库提供自动化脚本生成 `.env.market_data` 模板，避免重复手动维护 Redis、IB 连接配置。
- 模板与 `config/market_data_service.env.example` 内容同步，可通过脚本快速更新并在部署前按需修改。

## 2. 生成脚本
- 执行 `python scripts/env/generate_market_data_env.py`，默认写入 `config/market_data_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（例如 `--output ./deploy/.env.market_data`）。
  - `--overwrite`：若目标文件存在需显式带上该参数才会覆盖，防止误覆盖手动调优后的配置。
- 生成脚本会先加载根目录 `.env.example` 以及 `config/market_data_service.env.example` 的模板值，再叠加本地 `.env` 与进程环境变量，通过 `load_shared_env_values()`、`set_value_from_template()` 与 `apply_root_env_overrides()` 等助手函数合并，确保所有环境的默认值与示例模板保持一致。【F:scripts/env/generate_market_data_env.py†L17-L161】

## 3. 模板字段说明
- **FastAPI 元数据**：`MARKET_DATA_APP_NAME`、`MARKET_DATA_APP_VERSION`、`MARKET_DATA_DOCS_URL` 等控制服务标题、版本与 OpenAPI 文档路径；对应默认值直接来源于 `config/market_data_service.env.example` 与 `.env.example`，服务端加载器通过 `load_market_data_example_defaults()` 与 `load_market_data_api_settings()` 还原与 CLI 相同的基线。【F:src/market_data/config.py†L18-L204】
- **CORS 设置**：`MARKET_DATA_CORS_ENABLED` 及 `MARKET_DATA_CORS_ALLOW_*` 控制跨域访问；默认关闭，如需开放可根据部署域名填写。
- **Redis 通道**：`MARKET_DATA_REDIS_DOM_CHANNEL`、`MARKET_DATA_REDIS_TICKER_CHANNEL`、`MARKET_DATA_REDIS_BAR_CHANNEL` 与 `MARKET_DATA_REDIS_CHANNEL_PREFIX` 决定 DOM/行情推送所在的频道，需与主程序及前端约定保持一致；生成脚本同时会把同一组变量写入 Strategy / Risk 服务的 `.env` 模板，确保三方订阅同源频道。这些默认频道值与 `config/market_data_service.env.example` 中的 `MARKET_DATA_REDIS_*` 字段一致，可通过执行上文命令生成文件并核对。
- **订阅默认值**：`MARKET_DATA_DEFAULT_DEPTH_ROWS`、`MARKET_DATA_DOM_THROTTLE_SECONDS`、`MARKET_DATA_PRICE_THROTTLE_SECONDS`、`MARKET_DATA_BAR_THROTTLE_SECONDS`、`MARKET_DATA_AUTO_RESTART`、`MARKET_DATA_RESTART_DELAY_SECONDS` 以及默认 K 线参数（`MARKET_DATA_DEFAULT_BAR_SIZE`、`MARKET_DATA_DEFAULT_BAR_DURATION`、`MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW`、`MARKET_DATA_DEFAULT_BAR_USE_RTH`）决定订阅任务深度、节流与自动重启策略。
- **落盘配置**：`MARKET_DATA_PERSISTENCE_ENABLED` 控制是否开启 Parquet 持久化，`MARKET_DATA_PERSISTENCE_BASE_PATH`、`MARKET_DATA_PERSISTENCE_BARS_SUBDIR`（默认留空写入 `data/market-data/<timeframe>`，实际文件位于 `<symbol>/<YYYY>/<MM>/<DD>` 分区下）、`MARKET_DATA_PERSISTENCE_DOM_SUBDIR` 指定存储路径，`MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS`、`MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE`、`MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE` 控制后台写入批量与队列大小。
- **共享配置**：`REDIS_URL` 指向发布/订阅总线，`MARKET_DATA_PATH` 定义历史行情落盘目录，需确保部署节点具备读写权限并与主程序配置一致。若 `.env` 未指定这些键，脚本会使用 `.env.example` 的 `REDIS_URL=redis://127.0.0.1:6379/0` 与缺省 `MARKET_DATA_PATH` 作为填充值，方便本地快速启动。
- **IB 网关**：`IB_GATEWAY_HOST`、`IB_GATEWAY_PORT`、`IB_CLIENT_ID`、`IB_READ_ONLY` 等参数用于自动构造 `IBAsyncClient`，详细含义可参考《IB Connection Manager 指引》。

## 4. 部署建议
- 生成模板后，请结合实际账户与行情权限调整 `IB_*` 字段，尤其是 `IB_CLIENT_ID`（需在 Gateway/TWS 中唯一）。
- 生产环境建议为 `MARKET_DATA_REDIS_CHANNEL_PREFIX` 设置明确前缀（如 `prod.`）以区隔多套环境的数据通道。
- 若 Market Data 服务与主程序共用同一 Redis/MariaDB/文件系统，可通过在主 `.env` 中配置共享变量并在脚本执行前加载，确保脚本输出保持一致。
- 若启用了持久化，请为 `MARKET_DATA_PERSISTENCE_BASE_PATH` 提前创建挂载目录并保证写入权限；在容器部署时需把该目录映射到共享存储。
- 将最终 `.env.market_data` 纳入部署管道（例如 systemd、Docker Compose 或 Kubernetes Secret），服务启动时读取即可。

