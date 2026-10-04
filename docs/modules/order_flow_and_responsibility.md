# 订单流与模块职责

本地策略由 `src/strategy_spec_service` 运行。旧 Strategy、AI/News 交易链和独立 Simulation 不再参与订单执行。

## 信号到成交

1. Market Data 通过 Broker Runner 获取行情，并维护以部署标识为 owner 的订阅和历史缓存。
2. Strategy Spec 从已安装的版本构建工作流，产生带部署、版本、adapter/account 和追踪标识的信号。
3. Risk 执行 pre-entry 检查，拒绝不满足规则、能力或交易 gate 的请求。
4. Orders 通过共享客户端协议校验、提交与对账，Broker Runner 委托当前活动 adapter 执行。
5. Account 与 Orders 发布账户、持仓、订单和成交状态；SPEC 消费结果并更新运行、绩效与报告。
6. Exit Engine 由 Risk 根据资产与账户规则生成退出意图，Orders 执行和记录退出订单。

## 代码边界

- Backend 是认证、授权和代理层，不加载策略类、不直接调用 broker。
- SPEC 不导入 Account、Orders、Risk 或 Market Data 的实现，只使用共享 SDK 客户端与合同。
- Orders 是订单执行与对账入口；Broker Runner 管理唯一活动 broker 身份。
- Watchdog 是容器启停入口。业务服务提出恢复请求，不自行操作 Docker。
- Cloud/Worker 负责研究、回测与独立模拟；本地仅导入明确版本并运行部署。

## 数据追溯

`strategy_packages`、`strategy_package_versions`、`strategy_deployments` 和 `spec_runtime_events` 保存 SPEC 版本与运行关联。Orders 与 fills 保留已有的部署、策略、adapter/account、命令和运行标识，用于审计历史交易。

`strategies`、`strategy_risk_settings`、`news_trade_*`、`optimizer_*`、`exec_plans`、独立 `sim_*` 等旧表已从初始化 SQL 移除。历史字段不应被用来重新查询这些退役表。

## 控制台更新

账户、订单、行情与 SPEC 采用 REST 初始快照和 WebSocket 推送。实时日志使用 SSE；报告评估完成使用 `strategy_spec.reports` 通知。不以定时 HTTP 请求同步页面状态。
