# Phase 0 基线审计与修改方案

> 阶段状态：`ACCEPTED`  
> 分支：`alpaca_adapter`  
> 基线 commit：`dc52e23f171ce51013426e818aa79763087f5788`  
> 审计时间：`2026-07-15T01:03:11Z`  
> 关联计划：[alpaca_paper_adapter_development_plan.md](alpaca_paper_adapter_development_plan.md)  
> 本文是 Phase 0 的事前设计/修改方案。未收到明确的“批准 Phase 0 开发”前，不修改生产源码。

## 1. 阶段目标

冻结当前 Sim/IBKR Broker Runner 以及 Account、Orders、Market Data 的可重复行为基线，确认后续 adapter 切换安全预检所需的权威数据源，并为 Phase 1 的协议兼容改造建立测试护栏。

Phase 0 不实现 Alpaca、不改变 adapter entrypoint、不增加切换 API，也不重启任何业务服务。

## 2. 当前工作区证据

审计时的 Git 状态：

```text
branch: alpaca_adapter
HEAD: dc52e23f171ce51013426e818aa79763087f5788
untracked:
  docs/broker_runner/alpaca_paper_adapter_design.md
  docs/broker_runner/alpaca_paper_adapter_development_plan.md
```

上述两份未跟踪文件是本任务已生成的设计与开发计划，不是未知用户改动。Phase 0 新增本文后，生产源码仍无改动。

## 3. 当前调用链

```mermaid
flowchart LR
    STRATEGY["Strategy / Strategy Spec"] --> ORDERS["Orders Service :8101"]
    ORDERS --> CLIENT["BrokerRunnerClient"]
    ACCOUNT["Account Service :8100"] --> CLIENT
    MARKET["Market Data Service :8102"] --> CLIENT
    CLIENT --> RUNNER["Broker Runner :8115"]
    RUNNER --> LOADER["plugin_loader module:function"]
    LOADER --> SIM["src.broker_adapters.sim"]
    LOADER --> IB["src.broker_adapters.ibkr_paper"]
    RUNNER --> REDIS["trade/position/account/stream events"]
```

当前关键事实：

- Runner 在 `create_app()` 时读取一个 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 并加载一个 adapter。
- adapter handler、stream manager 和 resubscribe task 在 Runner lifespan 中绑定。
- Account、Orders、Market Data 已通过统一 Runner client 访问 broker，不需要为 Alpaca另开服务地址。
- Public 安装器仍在 `sim|ib` 中单选，并覆盖单一 entrypoint。
- TopBar adapter badge 不可点击，前端类型仍硬编码为 `sim | ib`。
- 主 API 已有通用服务 restart 入口，并委托 `SERVICE_WATCHDOG_URL` 的 `/watchdog/actions/services/{service}/restart`。

这些证据支持后续采用“单 active adapter + 受控重启”，不支持直接在进程内热替换。

## 4. Broker 订单号兼容审计

### 4.1 已兼容字符串的位置

- `orders.ib_order_id` 数据库列为 `VARCHAR(191)`。
- `OrderRecord.ib_order_id`、Orders API payload 和 repository 查询使用 `str | None`。
- `TradeUpdate.ib_order_id` 已是 `str | int | None`。
- 下单结果持久化前，`src/orders/service.py` 已对 `result.order_id` 使用 `str(...)`。

### 4.2 阻止 Alpaca UUID 的位置

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/dto.py::OrderResult.order_id` 仍为 `int`。
- `StockOrderRequest`、`FutureOrderRequest`、`OptionOrderRequest` 的 `order_id` 仍为 `int | None`。
- `src/orders/service.py` 的 stop modification 路径执行 `int(str(identifier))`，非数字 UUID 会得到 `invalid broker order identifier`。
- 某些 Orders submission/helper 参数仍命名为 `ib_order_id: int | None`，虽然最终 repository 使用字符串。

### 4.3 Phase 0 决策

本阶段不修改类型。Phase 1 必须完成 Orders adapter 字段硬切换，并明确区分：

- algo-trader 内部订单主键：保持 `int`。
- broker-native order ID：统一按不透明 `str` 处理，兼容 IB 数字文本与 Alpaca UUID。

不得把 Alpaca UUID hash/截断为整数，也不得另建仅供 Alpaca 使用的旁路字段。用户已明确不兼容或迁移历史订单，详细方案见 [order_adapter_schema_design.md](order_adapter_schema_design.md)。

## 5. Adapter 切换安全预检的数据源

### 5.1 运行策略

需要同时覆盖两套现存 runtime：

1. 传统 Strategy Service：主 API `GET /strategies` 返回 registered strategies；以服务返回的 `active`/runtime 状态为权威信息。
2. Strategy Spec Service：`GET /spec/deployments` 返回 deployment summaries；repository 直接读取 `strategy_deployments.status`，当前明确使用 `draft/running/stopped`。

Phase 5 实现时：

- 任一传统策略 active 或任一 Spec deployment 为 `running` 时阻止切换。
- 未知/新增状态采用 fail-closed：不能证明已停止就阻止切换。
- 任一策略服务不可达时阻止切换，不把“读取失败”解释为“没有策略”。

### 5.2 挂单

需要交叉检查：

1. 当前 broker：Broker Runner `GET /broker/orders/open`，调用 active adapter `request_open_orders()`。
2. 本地 Orders DB：`OrderRepository.list_open_orders()`，当前覆盖 `PendingSubmit/PreSubmitted/Submitted`。

任一来源存在记录或任一来源不可用，都阻止切换。只查数据库可能漏掉未同步 broker order；只查 broker 可能漏掉本地正在提交/等待确认的 order。

注意：当前 `list_open_orders()` 没有单独的 `PartiallyFilled` enum，partial fill 由 submitted 状态和 filled/remaining 字段表达；Phase 5 方案必须加入此 characterization case。

### 5.3 持仓

切换预检直接调用 Broker Runner `GET /broker/account/positions` 并要求刷新 active broker；Account Service snapshot 只作为一致性检查，不能替代 broker 实时查询。

- 任一数量绝对值大于容差即阻止。
- broker 查询或 Account Service 查询失败即阻止。
- 两者结果不一致即阻止并要求先 reconcile。

当前 Account route 的 `refresh` 描述仍写成 “Force refresh from IB gateway”，后续通用化时需要改名，但 Phase 0 不修改。

## 6. Watchdog 控制路径审计

已确认的生产边界：

- 主 API `src/server/routes/services.py` 的 restart endpoint 通过 `_post_watchdog_action()` 调用 `SERVICE_WATCHDOG_URL`。
- Public compose 已把 broker-runner 注册为 `restart_mode=watchdog`。
- Market Data 已存在向 `/watchdog/actions/services/broker-runner/restart` 发请求的恢复路径和测试样例。

Phase 5 应复用该 HTTP action，不得从主 API、Broker Runner 或前端调用 Docker CLI/API。

Phase 0 不进行真实 restart。批准后的 characterization test 使用 fake watchdog server/asserted request 验证：

- service name 固定为 `broker-runner`。
- payload 包含 reason/source/correlation ID。
- 非 2xx、超时和 `succeeded=false` 都成为明确失败。
- 不尝试第二种容器控制 fallback。

## 7. 已执行基线验证

### 7.1 通过

```text
conda run -n py311 pytest tests/broker_runner -q
27 passed in 13.81s
```

覆盖 Sim Runner、IBKR adapter delegation、stream manager、manifest/capabilities 和现有订单/行情行为。

```text
conda run -n py311 pytest \
  tests/test_account_service_refresh_budget.py \
  tests/orders/test_submit_order_idempotency.py \
  tests/test_market_data_contract_resolution.py -q
35 passed in 4.38s
```

覆盖 Account refresh、Orders submission idempotency 与 Market Data contract resolution 的当前兼容基线。

### 7.2 既有失败/环境问题

```text
conda run -n py311 pytest \
  tests/test_service_watchdog_modes.py \
  tests/test_server_routes_services_notifications.py -q
2 failed, 28 passed
```

两个失败均发生在 `tests/test_service_watchdog_modes.py`：测试未设置 `REDIS_URL`，`LocalLicenseManager.default()` 初始化时报 `RuntimeError: REDIS_URL is required for local license state`。该失败在本任务修改生产源码前已存在，应视为测试隔离缺口，不能归因于 Alpaca 实现。

另一次只选择 broker-runner restart 相关测试的运行超过 70 秒无结果，已人工中止；在 Phase 0 获批后需先隔离慢/挂起原因，再把稳定的 restart contract 纳入基线。

## 8. Phase 0 获批后的修改范围

Phase 0 只允许修改测试和文档：

1. 新增 broker protocol characterization tests：
   - Sim/IB manifest 与 capabilities golden assertions。
   - 数字 broker order ID 当前行为。
   - adapter unsupported capability 错误码。
2. 新增/整理 Account、Orders、Market Data 到 Broker Runner 的 contract smoke suite。
3. 为 watchdog tests 显式注入 license checker/Redis fixture，消除对开发机 `.env` 的隐式依赖；不修改生产 license 行为。
4. 增加 broker-runner restart HTTP action 的快速、无真实重启 contract test。
5. 保存脱敏的 manifest、capability、order event golden samples。
6. 更新本文的验证结果和 Phase 0 验收证据。

明确不修改：

- `src/`、`frontend/`、`public/setup_and_run.sh`、compose 和数据库 schema。
- adapter profile、SDK、Alpaca package、切换 API 或 UI。
- 任何运行中服务和真实 Paper 账户。

## 9. 文件级 Change List（待批准）

预计新增或修改：

```text
tests/broker_runner/test_contract_baseline.py
tests/broker_runner/fixtures/*.json
tests/test_service_watchdog_modes.py              # 仅测试依赖注入/fixture
tests/test_server_routes_services_notifications.py # 如需补 broker-runner restart case
docs/broker_runner/phase-0-baseline-review.md
docs/broker_runner/alpaca_paper_adapter_development_plan.md
```

开始开发前会基于当时最新工作区再次确认，若需要超出此列表，必须先补充方案并重新审核。

## 10. 并行流程

Phase 0 不并行。先稳定现有 characterization tests，再固定 golden samples，最后执行整组回归。这样可避免在基线本身未可信时同时修改多个测试面。

## 11. 验证方法（获批后）

必须全部满足：

```bash
conda run -n py311 pytest tests/broker_runner -q
conda run -n py311 pytest \
  tests/test_account_service_refresh_budget.py \
  tests/orders/test_submit_order_idempotency.py \
  tests/test_market_data_contract_resolution.py -q
conda run -n py311 pytest \
  tests/test_service_watchdog_modes.py \
  tests/test_server_routes_services_notifications.py -q
```

并执行：

- `git diff --check`
- 确认 `git diff -- src frontend public` 为空。
- golden fixture 扫描确认没有账户号、credential、host secret。

## 12. 部署/运行说明

Phase 0 不部署、不启动、不停止、不重启任何服务，只运行测试。

如果为了验证 test fixture 必须读取 `.env`，只允许读取必要的非敏感连接配置，不得把值写入测试输出或文档。任何后续真实服务控制都必须通过 `SERVICE_WATCHDOG_URL`。

## 13. 回滚

Phase 0 仅含新增测试/文档，回滚方式是撤销本阶段对应测试/文档 PR。不得使用 `git reset --hard` 或覆盖用户工作区。

## 14. 已知风险与审核问题

人工审核时需要明确确认：

1. Alpaca V1 只支持美股/ETF，不包含 futures。
2. 同意 broker-native order ID 在 Phase 1 统一为不透明字符串，内部数据库 order primary key 仍为整数。
3. 同意切换硬条件为：无运行策略、broker 与本地均无挂单、broker 与 Account 均无持仓且结果一致。
4. 同意任何预检依赖不可达或未知状态都 fail-closed。
5. 同意 Phase 0 只增加/修正测试与文档，不修改生产源码。
6. 同意先修正 watchdog 测试隔离，再把其结果作为后续切换验收证据。
7. 同意订单字段采用硬切换，不做历史数据迁移或兼容；具体字段和清理边界在 Phase 1 单独审核。

## 15. 人工审批记录

批准记录：用户已明确回复“批准 Phase 0 开发，并确认 Phase 0 文档第 14 节的 7 项审核结论。”

验收记录：用户已明确回复“验收 Phase 0，通过后生成 Phase 1 最终实施方案。”

验收时间：`2026-07-15T01:27:30Z`

当前状态：`ACCEPTED`

Phase 0 已按批准范围完成并通过人工验收。Phase 1 的最终实施方案见
[phase-1-orders-sdk-implementation-plan.md](phase-1-orders-sdk-implementation-plan.md)。该方案仍需单独批准，
Phase 0 验收不构成 Phase 1 开发授权。

历史门禁回复示例：

```text
验收 Phase 0，通过后生成 Phase 1 最终实施方案。
```

上述门禁已满足；当前停在 Phase 1 `WAITING_FOR_APPROVAL`，不修改 Phase 1 生产源码。

## 16. 实施结果与验收证据

实施完成时间：`2026-07-15T01:23:17Z`

实际修改严格限制为测试和文档：

```text
tests/broker_runner/fixtures/adapter_manifests.json
tests/broker_runner/fixtures/sim_trade_update_sequence.json
tests/broker_runner/test_contract_baseline.py
tests/test_service_watchdog_modes.py
tests/test_server_routes_services_notifications.py
docs/broker_runner/*.md
```

完成内容：

- 固化 Sim/IBKR Paper 完整 manifest/capability golden fixture。
- 固化 Sim 下单到成交的 `trade.placeOrder -> orderStatusEvent -> execDetailsEvent -> commissionReportEvent` 事件顺序。
- 增加 Account positions、Orders stock submit、Market Data historical bars 经 `BrokerRunnerClient` 的路径和 DTO smoke test。
- 为两个 watchdog `_run_once` 测试显式注入 license allow decision，测试不再隐式依赖开发机 `REDIS_URL`；生产 license 行为未修改。
- 增加 broker-runner restart 只调用 watchdog HTTP action 的测试，没有 Docker/command fallback。

验证结果：

```text
conda run -n py311 pytest tests/broker_runner -q
31 passed in 15.81s

conda run -n py311 pytest \
  tests/test_account_service_refresh_budget.py \
  tests/orders/test_submit_order_idempotency.py \
  tests/test_market_data_contract_resolution.py -q
35 passed in 4.04s

conda run -n py311 pytest \
  tests/test_service_watchdog_modes.py \
  tests/test_server_routes_services_notifications.py -q
31 passed, 2 warnings in 5.67s
```

两条 warning 是既有 Pydantic 2.12 classmethod validator deprecation，位于 `src/server/routes/orders.py:88` 和 `:104`，与 Phase 0 无关。

附加检查：

- 两个 golden JSON 均通过 `python -m json.tool`。
- fixture secret 扫描无 credential、API key、password 或账户号。
- `git diff --check` 通过。
- `git diff -- src frontend public` 为空，证明本阶段没有生产后端、前端或 Public 安装代码改动。

与事前方案的一个偏差：当前通用 restart API payload 只有 `reason/source`，尚未承载 correlation ID。Phase 0 作为 characterization 阶段没有越权修改生产 API；correlation ID 将列入 Phase 5 switch orchestrator 的事前设计和验收要求。

## 17. 最终验收复核

验收复核时间：`2026-07-15T01:27:30Z`

在收到用户验收指令后重新执行全部 Phase 0 gate：

```text
tests/broker_runner
31 passed in 15.60s

Account/Orders/Market Data focused contracts
35 passed in 3.89s

watchdog/notification contracts
31 passed, 2 warnings in 4.26s
```

两条 warning 仍是 `src/server/routes/orders.py:88/:104` 的既有 Pydantic validator deprecation，不影响 Phase 0 结论。`git diff --check` 通过，`src/`、`frontend/`、`public/` 仍无 Phase 0 生产代码变更。

第 14 节 7 项结论的最终处理：

1. Alpaca V1 美股/ETF范围已冻结，futures 明确排除。
2. native order ID 字符串化已进入 Phase 1 强制合同。
3. 切换三项硬条件已进入后续切换阶段门禁。
4. 依赖不可达/状态未知 fail-closed 已冻结。
5. Phase 0 实际变更严格限于测试与文档。
6. watchdog 测试隔离已修复且复跑通过。
7. Orders 字段硬切换、无历史迁移已进入 Phase 1 最终方案。

验收结论：`ACCEPTED`。
