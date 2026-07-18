# Phase 4 Alpaca Paper Adapter 与 Shadow 验证最终实施方案

> 状态：`LOCAL_DEVELOPMENT_COMPLETE_PENDING_REVIEW`  
> 方案日期：2026-07-15  
> 核心仓库基线：`alpaca_adapter@0621b1b71`  
> Adapters 仓库基线：`main@d0bedef25c792ed948ecc414f30dd618e907fc03`  
> Adapter submodule：`/Users/chenyu/work/opensource/algo-trader/adapters`  
> 预计开发时间：10–15 个工作日（不含人工审核、凭据审批和完整交易日 soak）  
> 默认运行影响：无；现有 Sim/核心 IBKR provider 和生产镜像保持不变

## 1. 审核门禁与前置条件

本文件是 Phase 4 开发前必须人工审核的最终设计/修改方案，不是开发授权。Phase 4 生产源码只能在以下条件全部满足后开始修改：

1. 人工明确验收 Phase 3；
2. 人工批准 Phase 4 开发并逐条确认第 16 节的 12 项审核结论；
3. Phase 3 的核心仓库与 adapters submodule 工作树保持干净，submodule 指针可从远程复现；
4. 默认生产路径继续使用当前 Sim/核心 IBKR provider，不安装、不选择 Alpaca package；
5. adapters 远程推送、package/release 发布、真实凭据探测、完整交易日 shadow soak 和任何真实 Alpaca Paper 订单仍分别需要额外人工批准。

> 2026-07-15 人工审核记录：Phase 3 已验收；第 16 节 12 项结论已确认；本地源码开发、自动测试、wheel/SBOM 构建和默认关闭集成已获批准。上述外部动作仍未获授权。

未满足上述条件时，只允许修改本方案和计划状态，不得提前实现 Alpaca package、核心集成或 capability gate。

## 2. 阶段目标与资产边界

Phase 4 目标是在统一 adapters 仓库内实现可独立安装的 Alpaca Paper adapter，使 Broker Runner 能在隔离环境中显式加载它，并完成美股/ETF 的只读、行情、订单和事件 contract 验证。

本阶段资产范围固定为：

- 支持：Alpaca Paper 的美国上市股票和 ETF，统一走 Broker SDK `StockOrderRequest`；
- 不支持：期货、期权、crypto、DOM、scanner、改单、零股、盘前盘后交易；
- 不把股票/ETF 指令转换成其他资产，不将期货指令降级成股票，不做 adapter fallback；
- 不实现 runtime adapter 切换 API、顶部栏切换 UI 或 Public 安装器，这些分别属于 Phase 5–7。

Alpaca 官方当前列出的 Trading API 资产是美国股票/ETF、期权和 crypto，期货仍是 roadmap，因此“使用 Alpaca Paper 支持期货交易”在当前 API 下不可实现，必须由 capability gate 显式拒绝。依据：[About Alpaca](https://docs.alpaca.markets/us/v1.1/docs/about-alpaca)、[Getting Started](https://docs.alpaca.markets/us/docs/getting-started)。

## 3. 当前代码基线与增量原则

### 3.1 已有基础

- Broker SDK `1.0` 已提供字符串 `adapter_order_id`、`adapter_execution_id`、订单/账户/行情 DTO、protocol 和安全默认关闭的 capabilities；
- Phase 2 profile registry 已具备 built-in/package discovery、显式 IBKR provider 和单 profile 启动能力；
- Phase 3 adapters 仓库已包含独立 IBKR package、contract test kit、artifact/SBOM 脚本和 Alpaca 预留目录；
- Orders schema 已使用通用 adapter 字段，不需要数据兼容或历史迁移；
- Account、Orders、Market Data 已经通过 Broker Runner client 使用通用 DTO。

### 3.2 本阶段增量原则

- 不改 Broker SDK 1.0 contract；若开发发现 SDK 必须破坏性变化，立即停止并重新提交设计审核；
- 不重写 Broker Runner、Orders、Account、Market Data 或 Strategy；只增加 profile、校验和必要的 capability gate；
- Alpaca vendor 逻辑只存在于 `adapters/packages/alpaca-paper`，不得进入核心 `src.*`；
- 核心代码不得通过 submodule 源码路径 import adapter，只能通过已安装 wheel、标准 entry point 和 Broker SDK 通信；
- 不修改数据库 schema，不迁移历史数据，不双写字段；
- 每个小批次必须保持当前 Sim/IB tests 通过，避免把 adapter 开发变成主链路重构。

## 4. Package、依赖与 API 兼容性设计

### 4.1 Package identity

```text
distribution: algo-trader-broker-adapter-alpaca-paper
import:       algo_trader_broker_adapter_alpaca_paper
entry point:  alpaca_paper = algo_trader_broker_adapter_alpaca_paper:create_adapter
adapter_id:   alpaca_paper
version:      0.1.0
protocol:     1.0
python:       >=3.11
```

建议目录：

```text
adapters/packages/alpaca-paper/
  pyproject.toml
  README.md
  CHANGELOG.md
  src/algo_trader_broker_adapter_alpaca_paper/
    __init__.py
    adapter.py
    settings.py
    clients.py
    lifecycle.py
    trading.py
    reconciliation.py
    market_data.py
    streams.py
    mapping.py
    errors.py
    py.typed
  tests/
```

### 4.2 依赖冻结

首个候选版本冻结为：

```text
algo-trader-broker-sdk >=1.0,<2.0
alpaca-py ==0.43.5
```

`alpaca-py` 是 Alpaca 官方 Python SDK；当前 PyPI 版本 `0.43.5` 发布于 2026-07-02。Phase 4 使用精确版本，不使用浮动上限；升级 SDK 必须由 adapter patch release、官方变更审计和 contract tests 驱动。依据：[alpaca-py repository](https://github.com/alpacahq/alpaca-py)、[PyPI alpaca-py](https://pypi.org/project/alpaca-py/)。

如果官方 SDK 没有公开 personal trading account activity 方法，允许 package 通过受限 `httpx` client 调用官方 Trading API activities endpoint，但必须同时满足：

- 只调用公开文档 endpoint，不导入或 monkey-patch SDK 私有成员；
- `httpx` 版本区间写入 package lock；
- request/response contract、超时、分页、限流和错误映射有 fixture tests；
- 不因此增加任何 live trading URL 配置项。

Alpaca package 不得依赖 `ib_async`、核心 `algo-trader` distribution、FastAPI、Redis、MariaDB 或 `src.*`。

## 5. 配置、凭据与 profile registry

### 5.1 环境变量

新增并仅由 `alpaca_paper` profile 读取：

```env
BROKER_RUNNER_ALPACA_API_KEY_ID=
BROKER_RUNNER_ALPACA_SECRET_KEY=
BROKER_RUNNER_ALPACA_DATA_FEED=iex
BROKER_RUNNER_ALPACA_REQUEST_TIMEOUT_SECONDS=15
BROKER_RUNNER_ALPACA_RECONCILE_LOOKBACK_HOURS=72
BROKER_RUNNER_ALPACA_MAX_CONCURRENCY=8
```

规则：

- key id 和 secret 在 profile 被启用时必填；不得从 IB、Sim 或其他变量继承；
- `DATA_FEED` 只允许 `iex|sip`，默认 `iex`；无 entitlement 时返回明确错误，不在 IEX/SIP 间 fallback；
- Paper trading endpoint 和 `paper=True` 固化在 adapter 代码中，禁止通过环境变量改成 live endpoint；
- timeout、lookback、concurrency 必须有上下界，非法值使 profile invalid；
- API、manifest、日志和异常不返回 secret，日志测试扫描 key/secret 原文。

Alpaca 的免费 Basic 市场数据计划对美股仅提供 IEX，SIP 完整覆盖需要相应订阅，因此 feed 必须显式配置并可诊断。依据：[About Market Data API](https://docs.alpaca.markets/us/docs/about-market-data-api)。

### 5.2 Registry 行为

核心新增已知 external descriptor `alpaca_paper`：

- package 未安装：profile 显示 `installed=false`、不可选择，但不是 unknown adapter；
- package 已安装且 SDK/manifest 匹配：可在 registry 开启时显式选择；
- 配置缺失或凭据 probe 失败：Runner `ready=false`，不得切回 Sim/IB；
- 任意未知 entry point 不得仅因已安装就自动成为 enabled profile，registry 只接受审核过的 adapter allowlist；
- 不增加 active selection 写接口，不实现运行时切换。

离线配置校验只检查格式与范围。只有明确选择 `alpaca_paper` 启动时才允许执行账户只读 probe；未选择的 profile 不连接外部网络。

## 6. Adapter capabilities 与订单约束

### 6.1 Manifest/capabilities

`alpaca_paper@0.1.0` 显式声明：

```text
asset_classes:       STK, ETF
order_types:         MKT, LMT, STP, STP_LMT
time_in_force:       DAY, GTC
market_data:         historical_bars, realtime_price, tick_by_tick
account_features:    account_summary, positions, pnl, position_updates
shorting:            true（仍需逐标的 shortable 校验）
partial_fills:       true
fractional:          false
replace:             false
options:             false
futures:             false
scanner:             false
dom:                 false
```

### 6.2 下单前硬校验

adapter 在调用 vendor API 前必须验证：

- `StockOrderRequest` 数量是正整数，不接受零股；
- currency 为 USD，资产状态 active、tradable，且属于 Alpaca `us_equity`；
- `SELL` 导致做空时，资产必须 `shortable=true`；
- order type/TIF 只能使用上面的显式交集；
- `outside_rth=true`、future/option request、改单和 unsupported market-data 方法返回稳定 capability error；
- ETF 在 Alpaca native API 仍是 `us_equity`，核心能力可声明 ETF，但 native order 不创造不存在的 vendor asset class。

验证失败不得提交远端请求，不得换订单类型/TIF，不得截断数量或自动选择相近标的。

## 7. 下单幂等、状态和错误映射

### 7.1 Client order ID 与不确定结果

为避免网络超时产生重复单：

1. Orders 在调用 Runner 前生成并持久化非空、全局唯一的 `client_order_id`；
2. Alpaca adapter 拒绝缺少 `client_order_id` 的新订单；
3. 每个 submit 只发送一次；
4. submit 超时后只按 `client_order_id` 做只读查询；
5. 能查到则返回既有 native order；仍无法确认则返回稳定错误 `broker_order_outcome_unknown`；
6. Orders 不把该错误标记为 `Rejected`，不自动重新提交，订单保持可 reconcile 的 pending/unknown 状态并产生审计事件。

取消操作只使用精确 Alpaca order UUID。取消返回 404 时必须读取订单：仅已处于 terminal 状态时可视为幂等完成，否则返回明确错误。

### 7.2 Native status 映射

| Alpaca 状态/事件 | Broker SDK 状态 | 规则 |
| --- | --- | --- |
| `accepted`, `pending_new`, `accepted_for_bidding` | `PendingSubmit` | 尚未确认工作中 |
| `new`, `held` | `Submitted` | 已接受 |
| `partially_filled` | `Submitted` | 同时携带 filled/remaining |
| `filled` | `Filled` | terminal |
| `canceled` | `Cancelled` | terminal |
| `replaced` | `Cancelled` | metadata 记录 native replaced relation；Phase 4 不主动改单 |
| `rejected` | `Rejected` | reason 脱敏后进入 metadata |
| `expired`, `done_for_day`, `stopped`, `calculated`, `suspended` | `Inactive` | 保留 native status |
| `pending_cancel`, `pending_replace` | `Submitted` | 等待后续终态 |
| 未知值 | `Unknown` | 记录诊断，不猜测 |

`order_cancel_rejected` / `order_replace_rejected` 不覆盖当前订单状态，只产生拒绝诊断和后续 reconcile。

### 7.3 成交 identity 与时间

- WebSocket fill 使用官方 payload 的稳定 `execution_id`；REST 补偿使用 account activity 的稳定 FILL activity ID；
- `adapter_execution_id` 不得由时间、价格、数量拼接生成；
- 相同 execution 的 stream/REST 事件在 SDK/Orders 层幂等；
- 所有 vendor timestamps 解析为 timezone-aware UTC，API/事件保留 `Z` 或 `+00:00`；
- 保存 Alpaca request ID 到脱敏 diagnostics，便于与官方支持定位问题。

Alpaca TradingStream 提供订单状态和成交事件；官方 account activities 的 FILL 记录包含 activity ID、order ID、数量和价格。依据：[WebSocket Streaming](https://docs.alpaca.markets/us/v1.4.2/docs/websocket-streaming)、[Account Activities](https://docs.alpaca.markets/us/docs/account-activities)。

## 8. Account、positions、reconciliation 与 market data

### 8.1 Account/positions

- `TradingClient(paper=True)` 获取 account、positions、orders 和 assets；
- account values 映射为通用 `AccountSummaryItem` tags，不增加 Alpaca 专属核心字段；
- daily PnL 可使用 `equity - last_equity`；vendor 未提供的 realized/unrealized 值返回 `None`，不得编造为 0；
- positions 保留 symbol、quantity、average cost、market price、market value、side 和 UTC timestamp；
- asset qualification 必须通过官方 assets endpoint确认 active/tradable/us_equity；
- reconcile 分页拉取 open/closed orders 和 bounded lookback 内 FILL activities，不能无限拉取历史。

### 8.2 Historical/live market data

- 使用 `StockHistoricalDataClient`、`StockDataStream` 和官方 stock data request models；
- Broker SDK timeframe 到 Alpaca timeframe 使用固定映射，不做小周期聚合、降采样或相邻周期 fallback；
- history 的 duration/end 先转换为明确 UTC 区间，再分页请求；
- live Last 来自 trade、BidAsk 来自 quote；MidPoint 只允许由同一 quote 的有效 bid/ask 计算；
- 订阅 bars/trades/quotes 时保持原 symbol 和 timeframe；队列事件必须携带实际 interval；
- feed entitlement 或数据缺失返回明确错误，不从 SIP 自动切换 IEX，也不使用缓存伪装实时值。

官方 SDK 分别提供 TradingClient/TradingStream、StockHistoricalDataClient/StockDataStream。依据：[TradingClient](https://alpaca.markets/sdks/python/api_reference/trading/trading-client.html)、[TradingStream](https://alpaca.markets/sdks/python/api_reference/trading/stream.html)、[Stock data](https://alpaca.markets/sdks/python/api_reference/data/stock.html)、[StockDataStream](https://alpaca.markets/sdks/python/api_reference/data/stock/live.html)。

## 9. 生命周期、并发与流恢复

`alpaca-py` 的同步 API 和阻塞 stream 不得阻塞 Broker Runner event loop：

- 同步 REST 调用通过 bounded executor/`asyncio.to_thread`，受 semaphore 和 request timeout 约束；
- `TradingStream` 与 `StockDataStream` 各自在受管线程运行，callback 用 `loop.call_soon_threadsafe` 回到主 loop；
- connect/disconnect 幂等，关闭时停止订阅、关闭 stream、join 线程并释放 executor；
- 重连采用有上限的指数退避并记录连接代次，禁止无限高频重连；
- 每类 stream 使用有界队列。order event 队列溢出必须标记 Runner not-ready、触发 REST reconcile 并告警，不得静默丢弃或伪造成交；
- 行情过载策略必须显式、可观测；不得阻塞订单事件；
- stream 恢复后先 reconcile，再恢复 ready；不得切换到另一个 adapter。

## 10. 核心集成与 capability gate

### 10.1 文件级修改范围

Adapters 仓库预计修改：

```text
packages/alpaca-paper/**
tests/contract/test_alpaca_paper_*.py
tests/repository/test_package_boundaries.py
scripts/build_artifacts.py
README.md
docs/compatibility-matrix.md
.github/workflows/**
```

核心仓库预计修改：

```text
src/broker_runner/profile_registry.py
src/broker_runner/profile_settings.py
src/broker_runner/settings.py
src/broker_runner/application.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/asset_capability.py        # 新增纯通用校验
src/orders/service.py
src/orders/config.py
src/strategy_service/**                     # 仅启动前 capability 校验接线
src/strategy_spec_service/**                # SPEC deployment 启动前校验接线
tests/broker_runner/**
tests/orders/**
tests/strategy_service/**
tests/strategy_spec_service/**
docker/Dockerfile.broker_runner
scripts/adapters/**                          # 本地 wheel/隔离 Runner 辅助脚本
docs/specification.md
docs/broker_runner/**
```

实际开发前再次运行 `rg` 确定最小文件集合；未列出的业务服务若确需修改，必须先在 implementation plan 偏差记录中说明，不能顺手重构。

### 10.2 Capability gate

新增通用后端 capability checker，只消费 Runner manifest/capabilities，不依赖 vendor SDK：

- Orders submit 在建立远端请求前验证 `sec_type + order_type + tif`；
- Legacy Strategy 启动前验证策略声明/primary contract 的 asset class；
- SPEC deployment 启动前验证规范化后的 contract、subscription 和 order target；
- `alpaca_paper` selected 时 capability gate 强制开启；配置关闭应使 Runner/调用服务 not-ready，而不是绕过；
- 当前 Sim/IB 默认行为不改变，Phase 4 不扩大已有策略的拒绝范围；
- 资产类型缺失或不明确时，在受限 Alpaca profile 下拒绝，不能用 symbol 名猜测或 fallback；
- 即使调用方漏检，adapter 仍拒绝 future/option request，形成双层防线。

服务之间继续只通过 HTTP/SDK DTO 交互，不新增 Orders→Strategy 或 Strategy→Orders 的代码依赖。

## 11. 开发批次与并行/非并行流程

### Batch A：Contract 冻结（串行，1–2 天）

1. 再次确认官方 SDK/version/endpoints；
2. 冻结 package identity、config、capabilities、status/error/timeframe mapping；
3. 先写 contract fixtures 和 unsupported behavior tests；
4. 审核任何相对本文的偏差。

Contract 未冻结前不并行实现。

### Batch B：Adapter package（可并行，4–6 天）

在共享 contract 已冻结后可分成三个互不写同一文件的流程：

- B1：settings、lifecycle、account、positions、assets；
- B2：orders、cancel、trade stream、reconciliation、幂等；
- B3：historical data、live bars/trades/quotes、stream lifecycle。

三路每天合并到 package integration tests；`adapter.py` 汇总接线由单一路径负责，避免并发冲突。

### Batch C：核心集成（部分并行，3–4 天）

- C1：allowlisted registry、strict settings、manifest/readiness；
- C2：Orders/Strategy/SPEC capability gate；
- C3：opt-in image target、本地隔离运行脚本和文档。

C2 必须等待 capability schema 冻结；不得与 Orders 主提交路径进行无关重构。

### Batch D：验证与部署候选（串行，2–3 天）

1. package clean-venv/wheel/SBOM；
2. core focused regression；
3. 默认关闭部署验证；
4. 经额外批准后执行只读凭据 probe、隔离 Paper flow 和完整交易日 shadow。

真实 Paper 订单测试始终串行，且不与 IB connection/provider 切换同时进行。

## 12. 验证方法与验收证据

### 12.1 无凭据自动测试

- fake REST/WS clients 覆盖 account/positions/assets/orders/cancel/reconcile/history/streams；
- 全部 native status/error/timeframe mapping 参数化测试；
- client order ID 超时后只读确认、outcome unknown、不自动 resubmit；
- stream 与 REST duplicate execution 幂等测试；
- future/option/crypto/fractional/outside-RTH/replace/DOM/scanner 明确拒绝；
- IEX/SIP 无 fallback、secret redaction、bounded queue/reconnect/shutdown tests；
- wheel 在不安装核心仓库的干净 Python 3.11 venv 中通过 Broker SDK contract suite；
- dependency scan 证明 wheel 不依赖 `ib_async`、核心 `src.*`、DB/Redis/FastAPI；
- reproducible wheel、checksum、SBOM 和 license report。

### 12.2 核心回归

至少执行：

```bash
conda run -n py311 pytest tests/broker_runner -q
conda run -n py311 pytest tests/orders -q
conda run -n py311 pytest tests/test_account_service_refresh_budget.py tests/test_ib_client_account_pnl.py -q
conda run -n py311 pytest tests/test_market_data*.py -q
conda run -n py311 pytest tests/test_strategy_service_runner_startup.py tests/test_strategy_market_data_health.py tests/strategy_spec_service -q
```

开发中新增的 capability、account、market data 和 strategy focused tests 必须加入上述命令。verification report 记录实际执行文件清单，不通过跳过测试或吞掉无测试目录来替代覆盖。

必测矩阵：

| 场景 | 预期 |
| --- | --- |
| 生产默认配置、未安装 Alpaca | 当前 Sim/核心 IB 行为不变 |
| registry 声明 Alpaca、package 未安装 | profile unavailable，启动不 fallback |
| package 安装、credentials 缺失 | profile invalid，secret 不泄露 |
| Alpaca selected、future strategy | 启动前明确拒绝 |
| Alpaca selected、future order API | Orders 和 adapter 两层拒绝 |
| Alpaca selected、stock/ETF | contract/integration flow 通过 |
| SDK major 不兼容/重复 entry point | Runner not-ready，明确诊断 |

### 12.3 需要额外批准的在线验证

按权限逐级执行，不能合并授权：

1. 只读 credential/account/assets probe；
2. 行情 stream shadow，不下单；
3. 人工指定标的、数量和时段的 Paper 下单/取消/成交；
4. 一个完整美股交易日的 order/data connection soak。

对账证据必须同时包含 Alpaca dashboard、Runner events、Orders DB、Account positions、UTC 时间线和脱敏 request IDs。任一未解释订单/成交/持仓差异均阻止验收。

## 13. 构建、部署与运行说明

### 13.1 默认关闭部署

Phase 4 的默认部署不得改变：

```text
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
BROKER_RUNNER_ADAPTER_ENTRYPOINT=src.broker_adapters.ibkr_paper:create_adapter
BROKER_RUNNER_IBKR_PAPER_PROVIDER=core
```

- 默认 broker-runner image target 不安装 Alpaca wheel；
- `docker-compose.yml` 不加入 Alpaca key/secret；
- 不修改 active selection；
- 通过现有 health/ready/manifest/capabilities 和 Sim/IB回归确认零行为变化。

### 13.2 Opt-in 构建与隔离运行

`Dockerfile.broker_runner` 增加显式 opt-in adapter target，且只从本地已生成、checksum 已验证的 wheel 安装。默认 target 保持原样，禁止构建时访问 PyPI 获取“最新 adapter”。本地验证优先使用 clean venv 和专用 Runner 端口，避免覆盖当前服务。

运行文档必须提供：

- wheel build/checksum/SBOM 命令；
- 创建隔离 env、设置非回显 credentials、显式选择 `alpaca_paper` 的命令；
- `/healthz`、`/readyz`、manifest、capabilities、account/positions/history/stream 的检查；
- 日志目录和 secret/request ID 排查方法；
- 凭据轮换与撤销；
- 恢复到默认 core provider 的步骤。

本阶段文档交付固定为：

```text
docs/broker_runner/phase-4-alpaca-paper-adapter-implementation-plan.md
docs/broker_runner/phase-4-deployment-runbook.md
docs/broker_runner/phase-4-verification-report.md
adapters/packages/alpaca-paper/README.md
adapters/docs/compatibility-matrix.md
```

deployment runbook 必须分别给出无凭据自动验证、默认关闭部署、经批准的只读 probe、经批准的 Paper order/soak 四套命令，不能让执行者误把其中一种授权扩展到另一种。

### 13.3 服务控制

生产/现有容器的启停、恢复和重启必须调用 `SERVICE_WATCHDOG_URL` 对应 watchdog HTTP action；主 backend、业务服务和前端不得调用 Docker API/CLI。本阶段默认关闭部署若需要 restart，也必须先做订单/持仓/策略/deployment 预检并建立维护租约。

## 14. Git、发布与回滚

### 14.1 两仓提交顺序

1. adapters 仓库本地开发并通过 package tests；
2. 生成 adapters 本地 commit 和验证报告；
3. 只有额外批准后才能 push adapters 远程；
4. 远程 commit 可获取且 CI 通过后，核心仓库才更新 submodule pointer；
5. 核心集成 tests 通过后生成核心本地 commit；
6. package tag、PyPI/GitHub release 和生产镜像发布分别等待批准。

禁止核心仓库引用未推送、不可获取的 submodule commit；禁止把 adapters 源码复制进核心仓库规避 submodule。

### 14.2 回滚

默认关闭部署的回滚顺序：

1. 保持/恢复 registry disabled 和 core IB entrypoint；
2. 通过 watchdog action 重启 broker-runner；
3. 验证 ready、manifest、active adapter 和现有 deployment heartbeat；
4. 回退核心 commit/submodule pointer；
5. opt-in image/venv 中卸载 Alpaca wheel。

本阶段无数据库 schema 变化，因此不需要数据迁移或回滚 SQL。发生 ambiguous Paper submit 时不得通过代码回滚或重复下单“修复”；必须先在 Alpaca dashboard/API 人工对账并保持 order gate。

## 15. 风险、退出条件与明确延期项

### 15.1 主要风险与控制

| 风险 | 控制 |
| --- | --- |
| 把 Alpaca 当作期货 broker | manifest + Strategy/Orders/adapter 双层拒绝 |
| SDK/API 版本漂移 | 精确 pin `alpaca-py==0.43.5`、contract fixtures、升级需 patch release |
| submit timeout 导致重复单 | 持久化 client order ID、单次发送、只读 reconcile、unknown outcome gate |
| stream/REST 重复成交 | 稳定 execution/activity ID 和 Orders 幂等唯一性 |
| 免费数据覆盖误解 | 默认 IEX、feed 显式、无 entitlement fallback |
| event loop 被同步 SDK 阻塞 | bounded executor、专用 stream 线程、timeout/semaphore |
| secret 泄露 | config namespace、API 脱敏、日志扫描、无 compose 默认注入 |
| plugin supply-chain/任意加载 | known adapter allowlist、exact wheel/checksum/SBOM、SDK major 协商 |
| 变更影响当前 IB | 默认不安装/不选择、focused regression、独立 Runner 验证 |

### 15.2 阶段完成条件

Phase 4 只有同时满足以下条件才可申请验收：

- 独立 Alpaca wheel 在 clean venv 通过全部 SDK contract tests；
- 美股/ETF account、positions、order、cancel、reconcile、historical/live data 闭环有自动测试证据；
- unsupported 能力均返回稳定错误，future strategy 和 future order 两层阻断；
- 默认 Sim/核心 IB 运行和测试无行为变化；
- secret、依赖边界、wheel checksum、SBOM、重连/队列/幂等测试通过；
- 需要凭据或 Paper 订单的验证若未获批准，报告明确标记 `NOT_EXECUTED_REQUIRES_APPROVAL`，不能伪称完成；
- 若人工批准完整交易日 shadow，不存在未解释订单/成交/持仓差异；
- verification report、deployment runbook、package README、兼容矩阵和 `docs/specification.md` 同步完成。

### 15.3 延期到后续阶段

- Phase 5：active adapter 切换状态机、锁、预检、watchdog restart、回滚；
- Phase 6：顶部栏 selector、WebSocket 状态与 toast；
- Phase 7：Public 多 adapter 安装器和默认镜像 package pin；
- Phase 8：正式 E2E、完整 Paper 订单验收和灰度；
- 未来独立阶段：Alpaca options/crypto；
- 期货：必须选择具备正式 futures API 的 broker，不纳入 Alpaca adapter。

## 16. 请求人工确认的 12 项审核结论

请逐条确认：

1. Phase 4 只支持 Alpaca Paper 美股/ETF；Alpaca futures 明确不可用并必须在 Strategy、Orders、adapter 三处阻断；
2. Phase 4 不实现 adapter runtime 切换、顶部 UI 或 Public 安装器；
3. package identity、entry point、`adapter_id=alpaca_paper` 和 Broker SDK protocol `1.0` 按本文冻结；
4. 首版精确依赖 `alpaca-py==0.43.5`，升级必须经过兼容性审核和 adapter patch release；
5. Paper endpoint 在代码中固化，默认 IEX，SIP 只允许显式配置且禁止 entitlement/feed fallback；
6. Phase 4 禁止 fractional、outside-RTH、replace、options、crypto、DOM 和 scanner；
7. 新订单必须先持久化 `client_order_id`；提交超时只读 reconcile，结果不确定时禁止自动重试；
8. 成交必须使用 Alpaca `execution_id`/FILL activity ID，禁止生成不稳定 execution identity；
9. known external adapter 使用 allowlist；未知 entry point 不因安装即自动启用，任何配置/加载失败均不 fallback；
10. 默认生产镜像、compose、active profile 和核心 IB provider 不变；Alpaca 只通过 opt-in artifact/隔离 Runner 验证；
11. adapters 远程 push、package/release 发布、真实凭据 probe、行情 shadow、Paper 订单和完整交易日 soak 均需分别额外批准；
12. 两仓严格按“adapters 可获取 commit → 更新核心 submodule pointer”提交，不产生 dangling gitlink。

建议审批文本：

> 验收 Phase 3，通过；批准 Phase 4 开发，并确认 Phase 4 最终实施方案第 16 节的 12 项审核结论；允许本地源码开发、自动测试、wheel/SBOM 构建和默认关闭集成，但 adapters 远程推送、package/release 发布、真实 Alpaca credential probe、行情 shadow、Paper 订单、完整交易日 soak 和生产 package provider 激活仍需分别单独批准。
