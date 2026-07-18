# Strategy Studio 架构设计

## 1. 设计目标

`Strategy Studio` 不是新的执行引擎，而是一个独立的 setup 工作台，负责把“策略 setup workflow”抽象成可复用节点。

职责边界固定为两段：

1. 选标的：screener / shortlist。
2. 生成 setup：technical thesis / options setup / risk-reward。

执行链路仍然留在现有 `strategy_service -> risk_service -> orders_service` 中。`Strategy Studio` 只负责 setup 与交易信号生成，不允许直接写订单。

这样做的原因有两个：

- 保持现有风控、订单、审计、运行时生命周期不被绕开。
- 让 Strategy Studio 后续可以复用为多个“AI setup workflow”，而不是写死成单一策略页面。

## 2. 帖子拆解与系统映射

当前首个策略 workflow 可以拆成 4 个机器可执行阶段：

| 策略步骤 | 系统阶段 | 主要输入 | 主要输出 | 当前落点 |
| --- | --- | --- | --- | --- |
| Flow + Momentum 选股 | `screener` | 股票池、近 1 月价格变化、异常期权活跃度 | 候选标的列表 | `strategy_studio_service` |
| Technicals，筛前 3 | `technical` | 1m/1h/1d/1w K 线、成交量、指标上下文 | thesis、entry bias、失效条件、holding horizon | `strategy_studio_service` |
| 1 周 DTE options chains + gamma + risk/reward | `options` | 期权链、OI/volume、Greeks、现价、thesis | `entry / target / stop / rationale` | `strategy_studio_service` |
| 生成最终信号 | `signal` | setup + strategy instance metadata | Redis 交易信号 | `strategy_service` 消费 |

这个 workflow 在当前项目里必须显式改造成：

- 市场与期权数据来自 `market_data` / `src.ib`
- 推理来自 `ati_shared_sdk.llm`
- 配置与草稿来自 `strategy_studio_service`
- 执行来自 `strategy_service`

## 3. 时间周期与持仓周期规则

这个 workflow 的关键约束不是 prompt，而是周期一致性。

默认约束如下：

- `screener.lookback = 1 month`
- `technical.primary_interval = 1d`
- `technical.execution_interval = 1h`
- `technical.holding_period_days = 5`
- `options.target_dte_days = 7`

解释：

- 月度价格变化用于确认 momentum，适合 swing setup 的上层方向判断。
- `1d` thesis + `1h` execution 适合 3-7 个交易日的持仓。
- 若计划持仓约 5 个交易日，则 1 周左右 DTE 才合理。

因此 Strategy Studio 的 schema 里必须显式保存：

- 分析周期
- 执行周期
- 持仓天数
- 目标 DTE

允许 LLM 调整，但不能隐式调整。若模型建议改周期，输出必须带理由并通过审计记录下来。

## 4. 服务边界

### 4.1 `strategy_studio_service`

新增独立 FastAPI 服务，结构与 `audit_service` 一致：

- 独立 `cloud/backend/src/strategy_studio_service/*`
- 独立 env 模板与生成脚本
- 独立容器与启动脚本
- 通过主程序代理暴露给前端

当前代码职责：

- 保存工作台配置
- 提供默认 pipeline blueprint
- 调用 `market_data` 检查期权能力 readiness
- 调用统一 `ati_shared_sdk.llm.LlmService` 跑阶段分析
- 生成可创建的策略草稿
- 发布测试/正式信号到 Redis
- 上报审计事件

### 4.2 `market_data`

期权相关功能必须先落在 `market_data`，不能在 Strategy Studio 中直接拼接 IB 低层接口。

当前已加的能力门禁：

- `GET /market/options/capabilities`
- `GET /market/options/chain`
- `GET /market/options/snapshot`

readiness 检查的本质不是业务接口，而是开发 gate：

- `contract_support`
- `option_chain_support`
- `greeks_snapshot_support`
- `missing_capabilities[]`
- `notes[]`

只有这里从 `partial/blocked` 走到 `ready`，Strategy Studio 的 options 阶段才能进入真实自动化。

当前实现不再提供 workflow 级别的降级数据：

- `market_data` 的期权链或快照查询失败时，直接返回明确错误。
- `strategy_studio_service` 的 LLM 调用失败时，直接返回明确错误。

这样页面、日志和 audit 会暴露真实依赖问题，而不是用伪造数据掩盖错误。

### 4.3 `strategy_service`

新增策略模板：

- `src/strategies/strategy_studio_signal_strategy.py`
- `strategy_type = "strategy_studio_signal"`

运行方式：

- 监听 Redis 频道 `strategy_studio.trade_signals`
- 过滤 `workflow_id / signal_source / symbol_whitelist`
- 将 setup 转换成标准 `StrategySignal`
- 继续走现有 risk / orders 流程

这样 Strategy Studio 只负责“生成 setup”，真正执行仍复用现有策略基础设施。

### 4.4 主程序网关

主程序新增：

- `src/server/routes/strategy_studio.py`
- `STRATEGY_STUDIO_SERVICE_URL`
- `STRATEGY_STUDIO_SERVICE_TIMEOUT`

职责：

- 鉴权
- 服务发现 / 直连 fallback
- `/strategy-studio/*` 与 `/api/strategy-studio/*` 代理
- OpenAPI 聚合

### 4.5 前端

前端新增：

- 左侧导航入口 `Strategy Studio`
- 页面 `/strategy-studio`
- API 封装 `frontend/src/services/strategyStudioApi.ts`

当前页面能力：

- 左侧策略列表，支持多 workflow context 创建、切换、删除
- 右侧详情标签页，按 `策略配置 / 工作流 / 绑定上线 / 运行状态 / Prompt` 分组
- CRUD workflow nodes
- 为每个节点选择 prompt 模板并点击生成
- 查看每一步的 `dataContext / output / llm log / audit event`
- 维护 Strategy Studio 专属 prompt 模板
- 生成策略草稿并创建执行实例
- 发布测试信号

## 5. 组件设计

### 5.1 后端组件

`cloud/backend/src/strategy_studio_service/config.py`

- 读取服务级 env
- 保存服务元数据、服务发现、Redis 与 MariaDB 连接配置；Studio 资产数据存储在 MariaDB

`cloud/backend/src/strategy_studio_service/repository.py`

- `StrategyStudioWorkflowDefinitionStore`
- 使用 MariaDB 持久化 workflow、binding、run 与 preset 数据

`cloud/backend/src/strategy_studio_service/service.py`

- workflow blueprint
- options capability 检查
- stage data context 构建
- `market_data -> dataContext -> llm -> stageRuns/audit` 编排
- draft strategy payload 生成
- signal 发布与审计

`cloud/backend/src/strategy_studio_service/api.py`

- 暴露工作台、blueprint、stage run、draft、signal 等接口

### 5.2 LLM 组件

复用 `packages/ati-shared-sdk/src/ati_shared_sdk/llm`，新增默认模板模块名：

- `strategy_studio_screener`
- `strategy_studio_technical`
- `strategy_studio_options`

这样模板配置、provider 配置、日志存储完全沿用现有系统，不重复造一套 prompt/template 管理。

### 5.3 审计组件

复用：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit_middleware.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit_logging.py`

当前事件粒度：

- `strategy_studio.workflow context.saved`
- `strategy_studio.stage.ran`
- `strategy_studio.signal.published`

建议后续把每个阶段都补成 run-step 级别事件：

- `strategy_studio.screener`
- `strategy_studio.technical`
- `strategy_studio.options`
- `strategy_studio.signal`

## 6. 数据契约

### 6.1 Workflows 配置

工作台配置至少包含：

- `context_id`
- `strategy_name`
- `watchlist_symbols[]`
- `screener.*`
- `technical.primary_interval`
- `technical.execution_interval`
- `technical.holding_period_days`
- `technical.allow_llm_override`
- `options.target_dte_days`
- `options.max_dte_days`
- `options.min_open_interest`
- `options.min_volume`
- `signal.channel`
- `signal.strategy_template`
- `signal.default_quantity`
- `signal.mode`

### 6.2 阶段输出

后续真实落地时，三个阶段的输出建议固定为严格 JSON schema；同时每一步都要保留输入侧的 `dataContext`：

`screener`

- `candidates[]`
- `flow_summary`
- `momentum_summary`
- `rejected[]`
- `dataContext.marketSnapshots[]`
- `dataContext.scannerResults[]`

`technical`

- `ranked_candidates[]`
- `primary_interval`
- `execution_interval`
- `holding_period_days`
- `thesis`
- `entry_bias`
- `invalidation`
- `dataContext.technicalSnapshots[]`

`options`

- `selected_contract`
- `target_dte_days`
- `entry_price`
- `take_profit`
- `stop_loss`
- `dataContext.capability`
- `dataContext.underlyingSnapshots[]`
- `dataContext.optionChains[]`
- `risk_reward`
- `gamma_levels`
- `reasoning`

`signal`

- `action`
- `symbol`
- `quantity`
- `entry_price`
- `take_profit`
- `stop_loss`
- `workflow_id`
- `metadata`

## 7. 部署形态

Strategy Studio 的运行/部署方式刻意对齐 Audit Service：

- 有独立 env 模板：`cloud/cloud/config/strategy_studio_service.env.example`
- 有独立 env 生成脚本：`cloud/scripts/env/generate_service_env.py strategy_studio`
- 有独立容器镜像：`cloud/docker/Dockerfile.strategy-studio-service`
- 有独立容器启动脚本：`docker/start_strategy_studio_service.sh`
- 有 `backend.sh` 服务入口：`./scripts/run/backend.sh strategy_studio`

Docker Compose 中：

- 新增容器 `strategy-studio-service`
- 默认端口 `8112`
- 通过 `AUDIT_COLLECTOR_URL` 接入 watchdog / audit 采集链
- 通过独立 `cloud/config/strategy_studio_service.env` 提供 `REDIS_URL` 与 `MARIADB_URL`
- 通过 Redis 服务发现解析容器内 market data

## 8. 第一条策略模板

Strategy Studio 的第一个策略不是“直接交易股票”，而是“根据 setup 生成信号，再由策略实例执行”。

当前模板是：

- `strategy_studio_signal`

其本质是一个信号消费者，具备以下复用价值：

- 以后任何 Strategy Studio workflow 都可以继续复用这个执行模板
- 只需要换 workflow id、symbol whitelist、阶段逻辑
- 执行、风控、订单通道不需要重复开发

## 9. 当前状态与下一步

当前代码已经具备：

- 独立服务骨架
- 主程序代理
- 前端入口页
- Strategy Studio 信号策略
- Options capability gate
- Audit-style 容器与启动方式

当前仍缺：

- `market_data` 中真实 option chain / Greeks 查询
- screener 所需的异常期权活跃度聚合
- stage run 的持久化 run history
- audit-service 中的 Strategy Studio funnel / issue 视图

因此当前版本的定位是：

- 架构与运行链路已打通
- 第一阶段的开发门禁已建立
- 真正的“帖子完整自动化”仍然取决于 `market_data` 期权能力补齐

## 10. 流程图

```mermaid
graph LR
  UI["Frontend /strategy-studio"] --> API["API Gateway /strategy-studio/*"]
  API --> Studio["strategy_studio_service"]
  Studio --> Workflows["workflow context store (DB config / file fallback)"]
  Studio --> MD["market_data"]
  MD --> IB["IB API"]
  Studio --> LLM["ati_shared_sdk.llm unified templates"]
  Studio --> Audit["audit collector / audit-service"]
  Studio --> Redis["strategy_studio.trade_signals"]
  Redis --> Strategy["strategy_service strategy_studio_signal"]
  Strategy --> Risk["risk_service"]
  Risk --> Orders["orders_service"]
```
