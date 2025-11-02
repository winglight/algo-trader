# Risk 服务开发计划

## 目标范围
- 在 `algo-okx/src/services/risk` 迁移现有风险管理引擎，支持账户、持仓、订单、策略级别的风控规则。
- 集成 OKX 的保证金模式、杠杆限制、资金费率等风险参数，提供实时拦截与告警。
- 与主程序、Orders、Strategy、Account 服务联动，实现预交易校验、事中监控、事后复盘。

## 核心任务
1. **架构与配置**
   - 按 `rules`, `engines`, `repositories`, `api`, `workers`, `serializers` 划分模块结构。
   - 在 `algo-okx/src/services/risk/config.py` 定义规则配置、阈值、通知渠道、数据库连接。
   - 迁移规则模板到 `algo-okx/config/risk_rules.yaml`，覆盖止损/止盈、持仓限制、净敞口、回撤、时间窗等。
2. **规则引擎实现**
   - 复用原项目策略：基于事件流的实时规则、批量计算的定时规则、指标订阅（行情/账户/订单）。
   - 实现 OKX 特有检查：逐仓/全仓保证金、自动减仓风险、资金费率预测、强平风险。
   - 维护规则注册中心与运行时状态缓存。
3. **拦截与通知**
   - 在下单流程中嵌入预交易校验（通过 REST API 或消息队列与 Orders 服务交互）。
   - 生成告警并推送至 Redis（`okx.risk.alerts`）、消息中心、邮件/Slack/钉钉。
   - 记录审计日志于数据库/文件，用于合规追踪。
4. **风险报表与回放**
   - 提供风险事件报表导出脚本 `algo-okx/scripts/export_risk_report.py`。
   - 实现回放工具 `algo-okx/scripts/replay_risk_events.py`，支持按时间区间回放风险事件用于复盘。
5. **监控与可视化**
   - 暴露风险指标（拦截次数、规则命中率、平均处理时延）至 Prometheus。
   - 提供 Grafana Dashboard 模板 `algo-okx/docs/monitoring/risk_dashboard.json`。
6. **测试与验收**
   - 单元测试：规则校验、阈值触发、拦截流程。
   - 集成测试：与 Orders、Account、Market Data 服务联调，模拟风控触发场景。
   - 回归测试：确保迁移后规则与原项目表现一致。

## 交付清单
- `algo-okx/src/services/risk` 源码、规则配置、脚本。
- Dockerfile、启动脚本、CI 工作流。
- 风控报表、监控 Dashboard、联调文档。

## 验收标准
- 风控规则覆盖现有功能，OKX 特有风险场景可实时拦截。
- 风险告警在前端可视化展示，并能联动订单/策略采取动作。
- 报表导出、回放工具、监控指标全部可用。
