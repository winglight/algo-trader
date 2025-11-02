# Account 服务开发计划

## 目标范围
- 在 `algo-okx/src/services/account` 中实现账户与持仓同步、保证金监控、资金曲线计算，替换为 OKX API。
- 与主程序后端、Risk 服务、前端保持数据契约一致，通过 Redis/消息队列广播账户事件。
- 支持沙盒与实盘环境切换，提供自动重连、速率控制和失败重试。

## 核心任务
1. **代码结构搭建**
   - 复制当前仓库 `src/services/account`（若存在）或相关模块到新目录，按包划分 `models`, `repositories`, `tasks`, `serializers`, `handlers`。
   - 在 `algo-okx/packages/okx_client` 中复用通用 REST/WebSocket 客户端，封装账户余额、持仓、账单查询接口。
2. **账户/持仓同步**
   - 编写定时任务从 OKX REST 拉取余额、持仓、资金费率，存储于 Mongo/PostgreSQL。
   - 实现 WebSocket 监听 `account`、`positions` 频道，将实时变更推送至 Redis（频道：`okx.account.updates`）。
   - 建立归一化数据模型，输出与原项目一致的字段（余额、权益、可用、冻结、保证金、PNL、杠杆等）。
3. **风险指标与报表**
   - 计算账户层指标：净资产、风险率、最大回撤、币种分布，写入 `algo-okx/data/account/*.parquet` 或数据库。
   - 提供导出脚本 `algo-okx/scripts/export_account_report.py`，供审计/报表使用。
4. **配置与脚本**
   - 生成 `algo-okx/config/account.env.example`，包含 API key、口令、密码、模拟盘开关、推送配置。
   - 在 `algo-okx/docker/account.Dockerfile`、`algo-okx/scripts/start_account.sh` 完成容器化与启动管理。
5. **监控与告警**
   - 集成 Prometheus 指标（拉取延迟、推送延迟、错误率），配置 Grafana dashboard（文档放置于 `algo-okx/docs/monitoring/account_dashboard.json`）。
   - 当风险率或可用保证金低于阈值时通过消息中心触发通知（复用原项目 `packages/notifier`）。
6. **测试与验收**
   - 在 `algo-okx/tests/services/account` 添加单元测试（API 客户端、数据归一化）与集成测试（沙盒环境拉取、推送验证）。
   - 编写联调说明 `algo-okx/docs/manuals/account_service_integration.md`，列出事件字段与错误处理流程。

## 交付清单
- `algo-okx/src/services/account` 代码、配置、脚本。
- Docker/启动脚本、CI 工作流（`algo-okx/pipelines/account.yaml`）。
- 监控仪表盘与联调文档。

## 验收标准
- 能在沙盒环境稳定同步账户与持仓，延迟 < 2s，失败自动重试。
- 前端仪表盘可实时展示账户资产、保证金、PNL；Risk 服务可获取所需字段。
- 报表导出与 Prometheus 指标正常，报警配置可触发通知。
