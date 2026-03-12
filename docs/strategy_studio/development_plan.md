# Strategy Studio 分阶段开发计划

## 1. 目标与顺序

这个模块的开发顺序不能按“先做页面、再接 AI”推进，而必须按“先确认数据能力、再接 workflow”推进。

原因很直接：

- 帖子里的最后一步依赖 1 周 DTE 的期权链和 gamma/Greeks。
- 当前系统还没有成熟的 options 数据面。
- 如果先把前端和 LLM 流程做全，最后仍会卡在关键数据缺口上。

所以整体顺序固定为：

1. 先做期权能力 readiness gate。
2. 再补 `market_data` 的真实期权数据接口。
3. 再让 LLM workflow 自动化。
4. 最后做 run history、审计分析和更多策略模板。

## 2. 当前已经落地的基础设施

本轮代码已完成的部分：

- 独立服务 `src/strategy_studio_service/*`
- 主程序代理 `/strategy-studio/*`
- 前端页面 `/strategy-studio`
- 新策略模板 `strategy_studio_signal`
- `market_data` 期权能力检查 `GET /market/options/capabilities`
- Docker / `backend.sh` / env 生成脚本接入

这部分的意义不是功能已经完整，而是把后续所有阶段的承载骨架先搭起来。

## 3. Phase 0：Options First 验证

### 3.1 目标

确认现有 `market_data + src.ib` 能否支撑帖子中的期权 setup 流程。

### 3.2 当前交付

- `market_data` 增加 `GET /market/options/capabilities`
- `strategy_studio_service` 聚合该 readiness
- 前端工作台展示 `ready / partial / blocked`

### 3.3 验收标准

- 能明确区分：
  - 合约构建是否可用
  - option chain 查询是否可用
  - greeks snapshot 是否可用
- 前端可直接看到 readiness 和缺失项
- 审计中可看到 stage 运行与信号发布事件

### 3.4 当前结论

当前系统具备：

- `OPT/FOP` contract builder 能力

当前系统缺少：

- 标准化 option chain query
- 标准化 greeks snapshot

因此当前 readiness 设计上应长期允许落在 `partial`，直到 `market_data` 补齐。

## 4. Phase 1：补齐 Market Data 期权数据

### 4.1 目标

把帖子真正依赖的数据能力放到 `market_data`，而不是塞进 Strategy Studio。

### 4.2 需要新增的能力

`GET /market/options/chain`

- 入参：`symbol / expiry / right / strike_min / strike_max / limit`
- 出参：标准化合约列表、bid/ask/last、volume、open_interest

`GET /market/options/greeks`

- 入参：`symbol / expiry / strike / right`
- 出参：`delta / gamma / theta / vega / iv`

`GET /market/options/activity`

- 入参：`symbol / lookback / expiry_window`
- 出参：异常活跃度、volume/OI 比率、call/put imbalance

### 4.3 代码修改范围

- `src/ib/client.py`
- `src/market_data/service.py`
- `src/market_data/routes/market.py`
- 缓存 / snapshot / parquet 策略

### 4.4 验收标准

- 至少 1 个真实标的可成功拿到近端到期的期权链
- 至少 1 个真实合约可成功拿到 Greeks 快照
- API 响应结构固定，能作为 LLM context builder 的稳定输入
- `GET /market/options/capabilities` 转为 `ready`

## 5. Phase 2：Workflow 自动化

### 5.1 目标

让 `screener / technical / options` 三个阶段真正成为可运行的 AI pipeline。

### 5.2 子任务

1. 构建 market context builder
   - 从 `market_data` 拉取 K 线、技术指标、期权链、Greeks
2. 固定阶段输入/输出 schema
   - 防止 prompt 漂移把结果变成自由文本
3. 对接 `src.llm.LlmService`
   - 统一 provider、模板、日志
4. 引入失败处理
   - 重试
   - fallback
   - 审计事件

### 5.3 当前已预留的模板模块

- `strategy_studio_screener`
- `strategy_studio_technical`
- `strategy_studio_options`

### 5.4 验收标准

- 用户可从前端直接运行阶段
- 每个阶段返回结构化 JSON
- 每步输入摘要、输出摘要都能审计
- 最终能生成标准信号 payload

## 6. Phase 3：Run History 与可观测性

### 6.1 目标

让“每一步输入输出都可见”从前端口号层面变成可复盘能力。

### 6.2 建议新增的数据表

- `strategy_studio_runs`
- `strategy_studio_run_steps`
- `strategy_studio_signals`

### 6.3 前端需要补的页面能力

- run list
- selected run detail
- step-by-step input/output
- audit 状态与失败原因

### 6.4 Audit Service 联动

建议在 `audit-service` 增加：

- `strategy_studio` funnel
- `strategy_studio` failure buckets
- `workflow_id / stage / symbol` 维度检索

## 7. Phase 4：首个完整模板策略

### 7.1 目标

把帖子中的 workflow 固化成第一个“可复制”的 Strategy Studio 策略模板。

### 7.2 模板定义

- 筛选：异常期权活跃度 + 月度价格确认
- 分析：技术面 thesis
- setup：近端期权链 + Greeks + gamma/risk-reward
- 输出：发往 `strategy_studio_signal` 的 setup 信号

### 7.3 可复用原则

后续所有策略都共享同一骨架：

- symbol universe
- stage orchestration
- audit model
- signal publication model

变化项只保留在：

- screener 逻辑
- technical 逻辑
- options / setup 逻辑

## 8. 前后端与部署修改清单

### 8.1 后端

- 新增 `src/strategy_studio_service/*`
- 新增 `src/strategies/strategy_studio_signal_strategy.py`
- 修改 `src/strategy_service/application.py`
- 修改 `src/strategy_service/config.py`
- 修改 `src/server/config.py`
- 新增 `src/server/routes/strategy_studio.py`
- 修改 `src/llm/service.py`
- 修改 `src/market_data/routes/market.py`

### 8.2 前端

- 新增 `frontend/src/pages/StrategyStudioPage.tsx`
- 新增 `frontend/src/pages/StrategyStudioPage.module.css`
- 新增 `frontend/src/services/strategyStudioApi.ts`
- 修改导航与路由

### 8.3 容器与运行脚本

- 新增 `docker/Dockerfile.strategy-studio-service`
- 新增 `docker/start_strategy_studio_service.sh`
- 修改 `docker/docker-compose.yml`
- 新增 `config/strategy_studio_service.env.example`
- 新增 `scripts/env/generate_strategy_studio_service_env.py`
- 修改 `scripts/run/backend.sh`

## 9. 最近一步建议

如果按实际可交付顺序推进，下一步最应该做的不是继续扩前端，而是完成：

1. `market_data` 的 option chain 接口。
2. `market_data` 的 greeks snapshot 接口。
3. 至少一个真实标的的端到端验证。

只有这三项通过后，再继续扩 Strategy Studio 的 AI 自动化和前端 run history，投入才不会浪费。
