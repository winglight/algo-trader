# 策略服务开发计划

## 目标范围
- 在 `algo-okx/src/services/strategy` 迁移现有策略运行框架，支持除 AI 预测与 Scanner 外的全部策略。
- 调整行情订阅、下单接口、风险交互以适配 OKX 现货与永续合约。
- 提供策略生命周期管理、参数配置、绩效跟踪、回测回放等能力。

## 核心任务
1. **框架搭建**
   - 复制当前策略运行器、调度器、事件总线、插件机制，划分 `base`, `strategies`, `executors`, `managers`, `repositories`, `api`。
   - 在 `algo-okx/src/services/strategy/config.py` 定义策略注册、默认参数、资源限制。
   - 集成消息队列/Redis 以处理策略事件、行情推送、订单指令。
2. **策略迁移**
   - 迁移以下策略：`buy_the_dip`, `opening_range_breakout`, `dom_mean_reversion`, `grid_trading`, `momentum`, `hedging` 等（按原项目实际存在）。
   - 更新 OKX 字段（`instId`, `tdMode`, `lever`, `posSide`）、交易规则（最小下单量、价格精度）与行情订阅。
   - 提供策略模板 `algo-okx/src/services/strategy/strategies/template_strategy.py` 供新增策略参考。
3. **参数与配置管理**
   - 构建策略参数存储（数据库或配置文件），支持版本控制、草稿、发布流程。
   - 在前端联动的 API 中实现策略创建、启停、参数更新、状态查询。
4. **绩效追踪与报表**
   - 计算策略收益、最大回撤、夏普比率、胜率、持仓分布等指标，写入数据库。
   - 编写报表脚本 `algo-okx/scripts/export_strategy_performance.py` 与可视化 Dashboard 模板。
5. **回测与回放**
   - 复用现有回测框架，适配 OKX 历史数据格式，提供 CLI `algo-okx/scripts/run_backtest.py`。
   - 支持策略回放、参数优化（Grid Search/遗传算法等），输出结果到 `algo-okx/data/backtests`。
6. **监控与告警**
   - 记录策略状态（运行中、暂停、异常）、错误日志、异常信号，通过 Prometheus/Grafana 展示。
   - 支持策略异常自动重启、通知（消息中心、邮件、IM）。
7. **测试与验收**
   - 单元测试：策略基类、事件队列、参数解析、指标计算。
   - 集成测试：策略与市场数据、订单、风险服务联调，验证信号触发与下单执行。
   - 回测验证：确保关键策略在历史数据上表现与原项目一致。

## 交付清单
- `algo-okx/src/services/strategy` 源码、策略集合、配置。
- Dockerfile、启动脚本、CI 工作流。
- 报表脚本、回测工具、监控 Dashboard、联调文档。

## 验收标准
- 策略服务可管理多策略并发运行，状态可视化，异常自动处理。
- 策略信号在 OKX 模拟盘执行正确，与 Orders/Risk/Account 联动无误。
- 回测/回放工具可用，性能指标输出准确。
