# Alpaca Paper Adapter 与运行时 Broker 切换详细设计

> 文档状态：待人工审核  
> 基线：`alpaca_adapter`（从 `main@dc52e23f171ce51013426e818aa79763087f5788` 创建），代码审查日期 2026-07-15  
> 适用范围：主交易程序、Broker Runner、Public 安装包、统一 Broker Adapters 开源仓库  
> 本文只定义设计，不授权进入任何阶段的开发。

## 1. 结论与范围修正

本需求可以渐进实现，不需要重写现有策略、Orders、Account 或 Market Data 服务。保留当前唯一的 Broker Runner 地址和统一协议，在 Runner 启动边界引入“已安装 adapter profile + 当前激活 profile”，通过受控重启切换 adapter。

但原目标中有一项当前不可实现：**Alpaca Paper 不支持期货交易**。Alpaca 官方当前列出的可交易资产为美股/ETF、期权和加密资产，futures 仍在 roadmap；Paper Trading 文档也只描述股票与加密资产。因此：

- Alpaca Paper V1 支持美股和 ETF。
- 期货继续由 IBKR Paper 或 Sim adapter 执行。
- 期货策略在 Alpaca 激活时必须在启动/下单前被 capability gate 拒绝。
- 不把期货订单改写成 ETF，不自动切回 IB/Sim，也不做任何静默 fallback。
- Alpaca 未来正式开放 futures 后，另行设计并经人工审核再扩展。

官方依据：

- [Alpaca About：当前支持 US stocks/ETFs、options、crypto，futures 在 roadmap](https://docs.alpaca.markets/us/docs/about-alpaca)
- [Alpaca Trading API：股票和加密交易，Paper 对所有用户开放](https://docs.alpaca.markets/us/docs/trading-api)
- [Alpaca Paper Trading：全球可注册 Paper Only，免费数据默认仅 IEX](https://docs.alpaca.markets/us/v1.4.2/docs/paper-trading)
- [Alpaca Paper 认证域名与独立凭据](https://docs.alpaca.markets/us/v1.1/docs/authentication-1)
- [官方 Python SDK `alpaca-py`](https://github.com/alpacahq/alpaca-py)

### 1.1 验收后的能力矩阵

| Adapter | 环境 | 美股/ETF | 期货 | 初始配置 | 可在 UI 切换 |
| --- | --- | ---: | ---: | --- | ---: |
| Sim | SIMULATED | 是 | 是 | 无需配置，始终存在 | 是 |
| IBKR Paper | PAPER | 是 | 是 | IB Gateway 与账户参数完整 | 是 |
| Alpaca Paper | PAPER | 是 | **否** | Paper API key/secret 校验通过 | 是 |

“当前激活 Alpaca”不等于“所有策略都可运行”。策略部署和订单提交必须同时满足 adapter capability。

## 2. 当前代码基线与最小改造点

当前实现已经具备可演进基础：

- `src/broker_runner/` 通过 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 加载一个 adapter。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/` 已包含协议、DTO、错误及下游客户端。
- Account、Orders、Market Data 统一访问 `broker-runner-service:8115`，无需因切换改变地址。
- `src/broker_adapters/sim/` 和 `src/broker_adapters/ibkr_paper/` 已实现两个 adapter。
- `src/server/routes/system.py` 已读取 Runner manifest。
- `frontend/src/components/layout/TopBar.tsx` 已显示 adapter badge，但不可点击且类型只支持 `sim | ib`。
- `public/setup_and_run.sh` 只能单选 `sim | ib`，并只写一个 entrypoint。

需要修正而不应绕过的兼容缺口：

1. `OrderResult.order_id` 是 `int`，Alpaca 原生订单号是 UUID；应向后兼容扩为 `int | str`，并审计任何 `int(order_id)` 路径。
2. `BrokerCapabilities.supports_futures` 默认值为 `True`；独立插件容易漏填造成错误放行，应改为安全默认 `False`，由 Sim/IB 显式声明 `True`。
3. `system.py` 目前把所有 `PAPER/LIVE` 环境识别为 IB；必须改为 manifest 驱动，不能再从环境类型猜 adapter。
4. `BrokerRunnerSettings.adapter_settings()` 混合 Sim 默认值和 `BROKER_RUNNER_IB_*`；需要按 profile 选择命名空间。
5. entrypoint 是任意字符串；UI 切换不得接收/执行用户提供的 Python entrypoint，只能选择安装时登记的 profile ID。

### 2.1 Orders 持久化字段通用化

`orders.ib_order_id`、`orders.ib_perm_id`、`orders.ib_open_close` 必须在接入新 adapter 前完成硬切换。用户已明确不需要兼容或迁移历史数据，因此不采用 dual-write/backfill：

- 新核心字段为 `adapter_id`、`adapter_order_id`、`adapter_order_ref`、`adapter_metadata`。
- `ib_open_close` 的通用业务含义由既有 `position_effect` 表达，IB 原生值仅进入受校验 metadata。
- 唯一约束必须包含 `adapter_id`，避免不同 adapter 的相同原生 ID 冲突。
- `order_fills.exec_id` 同步改为带 adapter scope 的 `adapter_execution_id`。
- 通过显式破坏性维护命令清空订单历史并重建相关 schema；应用 startup 不得自动删数据。

完整字段、JSON schema、API 和部署设计见 [order_adapter_schema_design.md](order_adapter_schema_design.md)。

## 3. 目标架构

```mermaid
flowchart LR
    UI["TopBar Adapter Selector"] --> API["Main API Switch Orchestrator"]
    API --> PRE["Safety + Capability Preflight"]
    PRE --> STORE["Redis Adapter Selection Store"]
    API --> WD["service-watchdog restart action"]
    WD --> RUNNER["Broker Runner :8115"]
    RUNNER --> REG["Installed Profile Registry"]
    REG --> SIM["Built-in Sim"]
    REG --> IB["IBKR Paper Plugin"]
    REG --> ALP["External Alpaca Paper Package"]
    RUNNER --> EVENTS["Normalized REST + Redis Events"]
    EVENTS --> SERVICES["Account / Orders / Market Data"]
```

维持以下不变量：

- 任一时刻只有一个 active adapter，避免同一策略误向多个 broker 下单。
- 下游服务仍只连接一个 Broker Runner URL。
- 策略和订单业务不 import Alpaca SDK。
- adapter 切换是控制面操作，不改变订单数据面协议。
- Broker adapter 源码统一进入独立的 adapters 开源仓库，不再继续放入核心仓库。

## 4. 统一开源 Broker Adapters 仓库

### 4.1 仓库与源码边界

IBKR Paper、Alpaca Paper 以及后续新增 broker adapter 统一放入一个独立 monorepo。建议仓库名 `algo-trader-broker-adapters`，不要为每个 broker 创建一个仓库，也不要再把新 adapter 放入核心仓库的 `src/broker_adapters/`。

```text
algo-trader-broker-adapters/
├── pyproject.toml                 # workspace 与统一 lint/test 配置
├── uv.lock                        # 或同类可复现 workspace lock
├── LICENSE
├── README.md
├── packages/
│   ├── ibkr-paper/
│   │   ├── pyproject.toml
│   │   ├── README.md
│   │   ├── src/algo_trader_adapter_ibkr/
│   │   │   ├── __init__.py
│   │   │   ├── adapter.py
│   │   │   ├── config.py
│   │   │   ├── mapping.py
│   │   │   └── streams.py
│   │   └── tests/
│   └── alpaca-paper/
│       ├── pyproject.toml
│       ├── README.md
│       ├── src/algo_trader_adapter_alpaca/
│       │   ├── __init__.py
│       │   ├── adapter.py
│       │   ├── config.py
│       │   ├── mapping.py
│       │   ├── streams.py
│       │   └── errors.py
│       └── tests/
├── tests/
│   ├── repository/                # entrypoint、manifest、依赖隔离检查
│   └── contract/                  # 调用公开 Broker SDK test kit
├── templates/adapter-package/     # 新 adapter 脚手架，不参与 wheel 构建
├── docs/
│   ├── adding-an-adapter.md
│   └── release-policy.md
├── tools/                         # release/contract helper，无 broker 业务逻辑
└── .github/workflows/             # 按 package 路径测试和独立发布
```

发布单元保持独立：

| 目录 | Distribution | Import | Adapter ID | Release tag 示例 |
| --- | --- | --- | --- | --- |
| `packages/ibkr-paper` | `algo-trader-adapter-ibkr` | `algo_trader_adapter_ibkr` | `ibkr_paper` | `ibkr-paper-v1.0.0` |
| `packages/alpaca-paper` | `algo-trader-adapter-alpaca` | `algo_trader_adapter_alpaca` | `alpaca_paper` | `alpaca-paper-v1.0.0` |

后续 adapter 使用相同规则新增 `packages/<adapter-id>/`。每个 package 有独立依赖、版本、wheel、README 和 integration tests；不能因为同仓就让 Alpaca 安装 IB client library，或让 IBKR 安装 `alpaca-py`。仓库根目录只提供 workspace 工具和统一质量门槛。

新增 adapter 必须从 `templates/adapter-package/` 生成，登记唯一 adapter ID 和 entry point，并通过仓库级 contract/依赖隔离测试后才可发布；不允许把第三个 broker 的代码塞进既有 IBKR/Alpaca package。

允许共享的仅是无 broker 语义的测试/发布工具。订单状态映射、重连、配置和 SDK client wrapper 必须留在各自 package，避免一个 broker 的特殊规则污染另一个 broker。

### 4.2 稳定 SDK 边界

独立插件不能依赖核心仓库内部路径 `ati_shared_sdk.common.broker`。采用渐进兼容方式：

1. 在核心仓库新增可独立构建的 `packages/broker-sdk/`，发布包名 `algo-trader-broker-sdk`。
2. SDK 只包含 adapter protocol、DTO、错误码、contract test kit 和版本协商，不包含业务服务。
3. 现有 `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/*` 暂时保留，改为兼容 re-export；原有 import 不在同一阶段批量迁移。
4. Runner 同时校验 SDK protocol major version 与 adapter manifest 要求。
5. adapters 仓库内所有 packages 只依赖公开 SDK；IBKR package 再依赖其 IB client library，Alpaca package 再依赖官方 `alpaca-py`，均不依赖 algo-trader 源码目录。

这一步是小范围“复制后 re-export”而非重写协议。旧 Sim/IB 测试必须保持通过后才能发布 SDK 1.0。

### 4.3 插件发现

两个 Python 包分别通过同一个标准 entry point group 注册：

```toml
# packages/ibkr-paper/pyproject.toml
[project.entry-points."algo_trader.broker_adapters"]
ibkr_paper = "algo_trader_adapter_ibkr:create_adapter"

# packages/alpaca-paper/pyproject.toml
[project.entry-points."algo_trader.broker_adapters"]
alpaca_paper = "algo_trader_adapter_alpaca:create_adapter"
```

Runner 只允许 profile registry 中登记的 `adapter_id`，再从 entry point group 解析工厂。保留当前 `module:function` 加载器只用于 Sim/IB 兼容，禁止从 UI/API 写入该字符串。

Public 镜像构建时分别安装经过测试并锁定版本的 IBKR 与 Alpaca wheels。安装脚本不在运行中执行无版本约束的 `pip install`，避免网络、持久化和供应链不确定性。

### 4.4 现有 IBKR Adapter 的渐进迁移

当前 `src/broker_adapters/ibkr_paper/` 不直接剪切或删除，按以下顺序迁移：

1. 为现有 IB 实现补齐 golden/contract tests，冻结行为基线。
2. 将实现复制到 adapters 仓库的 `packages/ibkr-paper/`，只改公共 SDK import 与 package 边界。
3. 核心与外部 IB wheel 对同一 fixture/假 gateway 运行 contract parity tests。
4. Public/Runner 镜像安装锁定的 IB wheel，但 active profile 仍保持旧实现。
5. 经人工审核后只切换 `ibkr_paper` profile 的插件来源，进行 Paper soak；旧实现保留为可显式选择的迁移回退版本，但不能自动 fallback。
6. 观察期和人工验收通过后，另开 PR 删除核心仓库内旧 IB 源码及兼容 entrypoint。

这保证“迁移 IB”和“新增 Alpaca”共享最终目录结构，同时不会把两项高风险改动一次性压到现有 IB 交易链路。

## 5. Adapter Profile Registry

### 5.1 Profile 模型

```json
{
  "adapterId": "alpaca_paper",
  "displayName": "Alpaca Paper",
  "environment": "PAPER",
  "plugin": "alpaca_paper",
  "pluginVersion": "1.x",
  "enabled": true,
  "configured": true,
  "configurationStatus": "valid",
  "requiredCapabilities": [],
  "capabilities": {
    "assetClasses": ["STK", "ETF"],
    "supportsFutures": false
  }
}
```

API 永不返回 secret、key 值、entrypoint 字符串或完整环境变量。配置状态只能是：

- `valid`：插件已安装，必填项齐全，凭据 probe 成功。
- `invalid`：已启用但配置缺失或校验失败，并返回无敏感信息的错误码。
- `unavailable`：镜像中没有插件或 SDK 版本不兼容。

Sim 始终 `enabled=true/configured=true`。IB 与 Alpaca 只有安装器明确选择且验证通过后才可切换。

### 5.2 配置命名空间

```env
BROKER_RUNNER_ENABLED_ADAPTERS="sim,ibkr_paper,alpaca_paper"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"

BROKER_RUNNER_ALPACA_API_KEY_ID="..."
BROKER_RUNNER_ALPACA_SECRET_KEY="..."
BROKER_RUNNER_ALPACA_PAPER_BASE_URL="https://paper-api.alpaca.markets"
BROKER_RUNNER_ALPACA_DATA_FEED="iex"
```

- Paper base URL 固定 allowlist，首版不允许设置 live 域名。
- Secret 只进入 `.env`/secret store，日志与接口必须脱敏。
- 免费 Paper Only 默认 IEX；安装器不能声称 SIP 全市场数据可用。
- 配置解析失败应使对应 profile 不可激活，不得取另一个 adapter 配置兜底。

## 6. Alpaca Paper V1 协议映射

### 6.1 官方 SDK

使用官方 `alpaca-py`：

- `TradingClient(..., paper=True)`：账户、持仓、订单、订单查询。
- `TradingStream(..., paper=True)`：trade updates。
- `StockHistoricalDataClient`：历史股票/ETF数据。
- `StockDataStream`：实时 trade/quote/bar。

同步 SDK 调用不得直接阻塞 FastAPI event loop；adapter 内通过受控 executor/async wrapper 调用，并限制并发与超时。WebSocket 生命周期由 adapter 自己管理。

### 6.2 初始能力声明

| 统一能力 | Alpaca V1 | 处理方式 |
| --- | --- | --- |
| Account summary / positions | 支持 | 映射标准 DTO |
| Stock/ETF MKT、LMT、STP、STP LMT | 支持，需逐项 contract test | 映射 Alpaca request model |
| DAY/GTC | 支持，按官方约束校验 | 不转换非法 TIF |
| Fractional shares | 首版关闭 | 待独立设计 qty/notional 和 TIF 后开启 |
| Short | 声明 broker/account 实际能力 | 下单前检查 asset/account |
| Future orders | 不支持 | `futures_trading_not_supported` |
| Options | 首版不支持 | `options_trading_not_supported` |
| DOM | 不支持 | `dom_not_supported` |
| Scanner | 首版不支持 | `scanner_not_supported` |
| Historical bars | 支持 | timeframe 明确映射，无自动降周期 |
| Tick-by-tick | 依据 Alpaca feed 能力 | 不支持的流显式拒绝 |

### 6.3 标识、时间和状态

- 订单号、execution ID、client order ID 全链路采用字符串安全表示。
- 所有 Alpaca 时间先转为带 `+00:00` 的 UTC，再进入 DTO/事件。
- 交易 session 判断使用 `America/New_York`，但不在 adapter 中伪造主程序业务规则。
- 保留 native broker status，同时映射统一状态；未知状态不得自动当作 filled/cancelled。
- Alpaca `X-Request-ID` 记录到结构化日志/审计字段，便于支持排障。
- REST reconcile 与 WebSocket trade update 必须按 broker order ID 幂等去重。

### 6.4 错误语义

外部错误映射为稳定错误码，例如：

- `broker_authentication_failed`
- `broker_rate_limited`
- `broker_order_rejected`
- `broker_market_closed`
- `broker_asset_not_tradable`
- `broker_data_entitlement_required`
- `futures_trading_not_supported`

原始响应中可能包含的凭据、headers 和账户信息不得透传到前端。

## 7. 运行时切换设计

### 7.1 为什么采用受控重启

首版不在 Runner 进程内热替换 adapter。当前 Runner 在 startup 时绑定 handler、stream manager 和 resubscribe task，热替换会同时改变连接、流和订单事件源，风险高。采用以下渐进方式：

1. active adapter ID 持久化到 Redis 控制键。
2. Broker Runner 启动时读取 active ID；若键从未创建，才使用安装时的 default ID 并写入键。
3. 主 API 完成安全预检和 selection staging。
4. 主 API 通过 `SERVICE_WATCHDOG_URL` 调用 broker-runner restart action。
5. Runner 使用相同服务地址重新加载目标 adapter。

业务服务和前端不得直接调用 Docker API/CLI。

### 7.2 切换状态机

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> VALIDATING: activate(target)
    VALIDATING --> BLOCKED: safety/capability/config failed
    VALIDATING --> RESTARTING: stage target + acquire lock
    RESTARTING --> VERIFYING: watchdog restart accepted
    VERIFYING --> ACTIVE: manifest/readiness match target
    VERIFYING --> ROLLING_BACK: timeout or startup failure
    ROLLING_BACK --> IDLE: previous adapter restored
    ACTIVE --> IDLE: publish changed + release lock
    BLOCKED --> IDLE
```

Redis 保存 `operation_id`、previous/target、状态、UTC 时间和错误码，不保存 secret。分布式锁保证同一时刻只有一个切换操作。

### 7.3 强制安全条件

首版没有 force switch。以下任一条件成立即返回可解释的业务拒绝：

- 有 running/starting/stopping 的策略 deployment。
- 当前 adapter 有 open/pending/partially-filled order。
- 当前 adapter 有非零 position。
- Orders/Account/Strategy/Risk 任一必要服务不可达，无法完成预检。
- 目标 profile 未配置、凭据 probe 失败、插件不可用或 SDK 不兼容。
- 当前 workflow/待启用策略需要目标 adapter 不具备的资产/订单/数据能力。
- 已有另一个切换 operation。

切换期间设置全局 order/strategy gate，所有新策略启动与新订单提交都返回 `broker_adapter_switch_in_progress`。只锁 UI 不锁后端是不够的。

### 7.4 失败与回滚

回滚不是 fallback，而是同一切换事务的明确故障恢复：

- 目标 Runner 未在超时内 ready，或 manifest adapter ID 不匹配时，orchestrator 将 selection 恢复为 previous ID并再次委托 watchdog 重启。
- 回滚成功：operation 状态 `failed_rolled_back`，前端显示 system error toast，active adapter 仍为 previous。
- 回滚失败：状态 `failed_manual_intervention`，order/strategy gate 保持关闭，页面持续显示阻断状态并给出运行手册链接。
- 任何情况下都不自动选择 Sim。

## 8. 控制面 API 与推送

主 API 新增管理员/本地授权边界下的接口：

```text
GET  /runtime/broker-adapters
POST /runtime/broker-adapters/{adapter_id}/validate
POST /runtime/broker-adapters/{adapter_id}/activate
GET  /runtime/broker-adapter-switches/{operation_id}
```

前端不轮询 operation。后端完成内部等待/验证后，通过现有 WebSocket 主动推送：

```text
broker.adapter.switch.started
broker.adapter.switch.blocked
broker.adapter.switch.completed
broker.adapter.switch.failed
broker.adapter.changed
```

列表响应包含 active/pending profile、可切换 adapter、安全 blocker、capability 和脱敏 configuration status。`activate` 必须支持 idempotency key，重复点击不能触发多个 restart。

## 9. 顶部栏交互

将现有 badge 改成 button + dropdown：

- 按钮始终显示当前 adapter、SIMULATED/PAPER 和连接状态。
- 菜单默认只允许选择 `configured=true && available=true` 的 profiles。
- Sim 始终可选；IB/Alpaca 仅配置有效时可选。
- 当前 profile 禁用重复选择。
- 点击目标后展示确认框，明确策略、订单和持仓必须为空。
- 切换中禁用按钮并由 WebSocket 更新状态，不轮询。
- 安全预检失败属于普通业务失败，使用 warning/info toast；5xx、restart/rollback 失败属于系统异常，使用 error toast。
- UI 不自行判断能否切换；所有 blocker 和最终状态以后端为准。

现有 `BrokerAdapterInfo.kind: 'sim' | 'ib'` 改为通用 `adapterId`，颜色由 environment/status 决定，不再为每个 broker 增加条件分支。

## 10. Public 安装器

### 10.1 交互流程

单选 `sim|ib` 改为配置多个 profile：

1. Sim 自动启用，不提示凭据。
2. 询问是否配置 IBKR Paper；若是，沿用现有 IB 参数采集与校验。
3. 询问是否配置 Alpaca Paper；若是，读取 Paper API key ID、secret key，base URL 固定为 Paper，data feed 默认 `iex`。
4. 对选中的 adapter 执行配置格式校验；网络可达时调用只读 account probe。
5. 从已配置 profiles 中选择初始 active adapter。
6. 写入完整 enabled list、default ID 和每个 adapter 独立配置。
7. 启动公共 compose；只要 IB 被配置，就启用其 gateway profile，由 watchdog 统一管理其生命周期。

命令行 secret 输入不得回显，重跑安装器时不得把旧 secret 打印出来。非交互安装通过明确的环境变量完成，缺失必填值直接失败。

### 10.2 镜像与依赖

- Public broker-runner 镜像固定安装受支持版本的 `algo-trader-adapter-ibkr` 与 `algo-trader-adapter-alpaca` wheels。
- 两个 wheel 来自统一 adapters 仓库的独立 package release，并在核心构建中分别锁定 hash/version。
- 安装器只启用/配置已随镜像交付的插件，不执行 `pip install latest`。
- compose 继续只暴露一个 broker-runner 服务，不为 Alpaca 新建第二个业务端口。

## 11. 数据、审计和可观测性

切换审计至少记录：

- `operation_id`、actor、previous/target adapter、request/correlation ID。
- preflight 结果和 blockers。
- watchdog request/result。
- ready/manifest 验证结果、回滚结果。
- 所有时间使用 UTC。

日志字段至少包括 `adapter_id`、`adapter_version`、`adapter_order_id`、`client_order_id`、`alpaca_request_id`（如有）。严禁记录 API secret 和完整认证 header。

关键指标：连接状态、重连次数、REST latency/error/rate-limit、stream lag、reconcile 差异、切换成功/失败/回滚耗时。

## 12. 明确不在本次范围

- Alpaca Live、OAuth/Broker API、多用户账户托管。
- Alpaca futures（当前不存在）。
- Alpaca options/crypto、fractional/notional order。
- 多 adapter 同时 active、按 symbol 自动路由、跨 broker 组合持仓。
- Runner 进程内 hot swap。
- 自动将不兼容订单转换为其他资产或发送到其他 broker。
- Sim adapter 外移；Sim 继续作为核心内置、无需配置的测试 adapter。
- 未完成 parity、Paper soak 和独立人工验收前删除核心仓库内现有 IB adapter 源码。

## 13. 设计决策摘要

| 决策 | 选择 | 原因 |
| --- | --- | --- |
| Alpaca futures | 不实现，显式拒绝 | 官方当前不支持 |
| Orders IB 字段 | 硬切换为 adapter 通用列 + 受校验 JSON，不迁移历史 | 避免新 adapter 继续依赖 IB 语义 |
| 插件源码 | 一个独立 adapters monorepo、每个 broker 一个 Python package | 便于持续增加 adapter，同时隔离依赖和发布 |
| 核心协议依赖 | 发布最小 broker SDK + 旧路径 re-export | 不让外部插件依赖内部源码，又避免批量迁移 |
| adapter 选择 | allowlisted profile ID | 防止任意代码加载与配置污染 |
| 切换方式 | Redis selection + watchdog 受控重启 | 复用现有单 Runner，风险小于热替换 |
| 切换安全 | 无持仓、无挂单、无运行策略 | 防止切换后失去原 broker 风控与监控 |
| 失败处理 | 显式事务回滚；失败则保持 gate | 无静默 fallback |
| 前端刷新 | 后端 WebSocket 推送 | 遵守禁止轮询约定 |
