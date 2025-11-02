# Market Data 服务开发计划

## 目标范围
- 在 `algo-okx/src/services/market_data` 复制现有行情服务框架，支持 OKX 现货、永续合约的实时/历史数据。
- 提供 WebSocket 订阅、REST 补数、数据清洗与持久化能力，为主程序、策略、风险服务供数。
- 保持多租户订阅管理、节流限频、断线重连与监控报警能力。

## 核心任务
1. **基础设施迁移**
   - 在 `algo-okx/src/services/market_data/__init__.py` 搭建应用入口，加载配置、日志、指标。
   - 复用 `packages/okx_client` 中的 WebSocket/REST 客户端，支持频道：`tickers`, `books5`, `candle*`, `trades`, `index-candle`, `funding-rate`。
   - 按照现有服务规范实现 `run.py` 启动脚本与 CLI 参数。
2. **订阅管理与推送**
   - 在 `subscriptions.py` 中实现订阅生命周期管理、重连策略、节流控制；持久化订阅状态到 Redis/数据库。
   - 将接收的数据转换为统一格式，推送至 Redis（`okx.market.*`）、Kafka（若原项目使用）、以及直接写入共享内存供策略消费。
3. **数据存储与回放**
   - 建立 `algo-okx/data/market_data/<symbol>/<interval>.parquet` 目录结构，采用批量写入策略。
   - 提供回放 API/脚本（`algo-okx/scripts/replay_market_data.py`）供策略回测及风控回放。
4. **历史补数与缓存**
   - 通过 OKX REST 接口实现历史 K 线、交易、Funding Rate 拉取，兼容分页与速率限制。
   - 构建本地缓存（Redis/Mongo）加速前端查询，并设置缓存过期与刷新机制。
5. **监控与告警**
   - 记录延迟、断线次数、数据缺失等指标，输出 Prometheus metrics。
   - 配置数据质量告警，当数据缺口或延迟超阈值时发出通知。
6. **测试与验收**
   - 单元测试：WebSocket 消息解析、REST 接口分页处理、数据归一化。
   - 集成测试：模拟订阅多个币对的实时推送，验证推送到 Redis/Kafka 与数据落盘。
   - 性能测试：评估高频行情下 CPU/内存占用和吞吐。

## 交付清单
- `algo-okx/src/services/market_data` 源码、配置、脚本。
- Dockerfile、启动脚本、CI 配置。
- 数据目录初始化脚本与监控 Dashboard（`algo-okx/docs/monitoring/market_data_dashboard.json`）。

## 验收标准
- 至少支持 100 个交易对的实时订阅，稳定运行 24 小时无数据丢失。
- 历史补数与回放功能通过 QA 验证，前端及策略可无缝消费。
- 监控指标齐全，告警链路通畅。
