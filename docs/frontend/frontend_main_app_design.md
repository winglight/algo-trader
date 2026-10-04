# 本地控制台前端

主应用位于 `frontend/`，使用 React、TypeScript、Redux 和 Vite。Cloud Studio 前端在独立仓库维护。

## 页面与入口

Dashboard 展示账户、持仓、Watchlist、订单、行情、SPEC 策略、风控和可见的 Screeners。移动监控按页签延迟加载相同业务模块。SPEC Runtime 负责导入、版本与部署；SPEC Reports 展示本地运行与评估报告。

保留 Orders、Risk Rules、Exit Engine、PnL Calendar、Audit、Settings、Logs、Documentation、登录和授权流程。旧策略配置、AI Model Ops、News/News LLM Trade、Optimizer 与独立 Simulation 页面已移除。

## 数据与状态

| 模块 | 初始/分页接口 | 后续更新 |
| --- | --- | --- |
| Account / Positions | `/account/*` | 账户与行情推送 |
| Watchlist | `/account/watchlist/*` | 行情与 Watchlist 推送 |
| Orders | `/orders` | 订单快照与增量事件 |
| 行情 / 订阅 | `/market/*`、`/data/market/*` | Market WebSocket 频道 |
| SPEC | `/spec/*` | `strategy_spec.runtime`、订阅状态与 metrics |
| SPEC Reports | `/spec/runtime/*` | `strategy_spec.reports` 完成通知后刷新 |
| Screeners | `/screeners/*` | Screener realtime，缺口或重连时补快照 |
| Logs | `/system/logs` | `/system/logs/events` SSE |

通用行情订阅状态存放在 `marketSubscriptionsSlice`，与策略实现解耦。日期聚合和时间格式化工具位于 `src/utils`，不依赖旧策略目录。

## 请求生命周期

页面按需加载，初始快照与后续事件分工明确；组件卸载、日志弹窗关闭或筛选变化时清理旧请求和订阅。服务状态、筛选器摘要、报告评估及实时日志不再使用前端定时 HTTP 轮询。WebSocket 的心跳/重连与本地时间显示定时器继续保留。

SPEC 的 Local LLM Provider 配置入口位于策略面板，PnL AI 复盘也使用该 Provider。退役的通用 LLM 模板/内容日志控制台不再提供入口。

## 验证

```bash
npm run check
```

该命令执行 lint、类型检查、生产构建和前端测试。Broker Runtime 和端到端验收另有独立脚本。
