# Phase 5：Crypto Perpetual Paper 设计方案

## 1. 文档状态

| 项目 | 内容 |
| --- | --- |
| 阶段 | Phase 5 — Crypto Perpetual Paper |
| 状态 | `IMPLEMENTED_AWAITING_REVIEW` |
| 文档日期 | 2026-08-15 |
| 设计分支 | `codex/phase-5-crypto-perpetual-paper-design` |
| 主仓库基线 | `bac48b99577754ef230bc9d41fad68b4ccc8ea23` |
| Adapter 仓库基线 | `2415f68e4419224c7970b680c7ecec95ab630cb9` |
| Shared SDK 基线 | `2b99716ed124bd956edd15635108d5f6791b77ce` |
| Frontend 基线 | `3c2f54b8d1a671d30b90988ce10e485d558be52f` |
| 目标环境 | OKX Demo Trading / Paper only |
| 执行范围 | BTC/USDT、ETH/USDT 的 USDT-settled linear perpetual |

本设计已完成离线代码实现，当前等待实现审核。实现没有应用数据库迁移、部署服务、连接账户、设置账户模式/杠杆或提交订单；这些动作仍需 runbook 的独立 gate 批准。

## 2. Phase 4 准入结论与人工例外

### 2.1 原始证据

Phase 4 审核文档仍停留在 `APPROVED_FOR_DEVELOPMENT`，没有进入 `VALIDATED/COMPLETED`。当前工作区中最新 Gate F 证据为：

- `logs/phase4/gate-f-soak-v13-20260813T180300Z/summary.json`：`FAIL`，运行 `117016.369` 秒，失败原因为 `maximum continuous soak outage exceeded`。
- `logs/phase4/gate-f-soak-stream-v13-20260814T050600Z/summary.json`：`FAIL`，运行 `77008.502` 秒，失败原因为 `maximum continuous gap exceeded for ETH/USDT:ticker`。
- 两份证据分别完成于 `2026-08-15T02:34:03.821267Z` 和 `2026-08-15T02:30:06.177176Z`；不得改写成 `PASS`。

### 2.2 本阶段采用的例外

用户于 `2026-08-15T09:35:12Z` 明确确认：上述 Gate F 失败由网络问题导致，本次判断可以忽略这一 Phase 4 完成条件，允许 Phase 5 开始。

该指令作为**阶段准入例外**记录，但边界如下：

1. 不改变 Phase 4 原始 evidence、review 状态或完成结论。
2. 不证明 Phase 4 已通过 48 小时 soak。
3. 允许准备并审核 Phase 5 文档；Phase 5 代码仍需本阶段单独 `APPROVED`。
4. Phase 5 自己的行情、私有流、reconciliation、故障演练和 soak 门禁不得引用该例外缩短或跳过。
5. 如果后续证据表明 Phase 4 失败并非单纯网络问题，或发现订单、成交、余额、持仓 drift，立即触发项目级停止条件并重新审核。

上述结论是设计提交审核时的历史门禁。用户随后于
`2026-08-15T09:59:39Z` 批准设计并明确要求开始开发；批准记录、约束与 commit
见 `phase-5-review.md`。因此当前授权覆盖离线代码、测试与文档实现，但仍不覆盖
credential 接入、schema apply、部署、账户 mode/leverage mutation 或订单 mutation。

## 3. 当前代码证据

### 3.1 可以复用的结构能力

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/unified_runtime.py`
  - 已定义 `AssetClass.CRYPTO_PERPETUAL`。
  - `InstrumentRefV1` 已包含 settlement、contract multiplier、quantity step 和 `perpetualContractKind`。
  - `validate_u5_instrument_identity()` 已要求永续显式声明 `LINEAR/INVERSE`。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/multi_asset_market_data.py`
  - 已注册独立 `mark`、`index`、`funding` 对象，且只允许 `CRYPTO_PERPETUAL`。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_domains.py`
  - 已注册 `crypto_perpetual_24x7`，UTC 日切，并对 mark/index/funding 声明数据要求。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/multi_asset_oms.py`
  - 已有 Decimal V2 order/fill/balance/position/reconciliation DTO，支持 `reduceOnly` 和 `positionEffect=CLOSE`。
- Phase 4 已提供 OKX Demo sandbox 约束、V2 order mapping、quantizer、私有流、REST reconciliation、target-scoped identity 和 secret redaction 的实现参考。

### 3.2 当前不能直接用于永续执行的缺口

- `src/orders/service.py` 根据 active adapter 把 `ccxt_crypto` 无条件归为 `CRYPTO_SPOT`，并生成 `crypto-spot:*` identity、`reduceOnly=false`、`positionEffect=AUTO`。
- `src/market_data/service.py` 只为 `CRYPTO_SPOT` 和 Spot pair 保留 CCXT 路由，没有生产级 mark/index/funding lifecycle。
- `src/risk_service/` 没有调用 Shared SDK 的 `crypto_perpetual_24x7` 数据门禁，也没有 maintenance margin、liquidation distance 或 funding exposure evaluator。
- `adapters/packages/ccxt-crypto/` 固定 Spot allowlist、`tdMode=cash`、Spot balance-as-position 语义，并明确拒绝 `reduceOnly`。
- `BrokerPositionV2` 没有 leverage、margin mode、initial/maintenance margin、liquidation price 或 ADL 信息；现有结构不能单独证明永续持仓风险。
- 当前 backtest/simulation 主要处理 price、fee 和 slippage，没有版本化 funding ledger 与 liquidation 约束闭环。
- Phase 4 当前使用单一 Spot profile/target；永续不得复用 Spot execution target、market-data target、reconciliation key 或账户基线。

这些结构契约只是接缝，不构成永续 capability。任何 manifest 在相应实现、认证与门禁完成前都必须保持 `CRYPTO_PERPETUAL` disabled。

## 4. 阶段目标

1. 在 OKX Demo Trading 支持 `BTC/USDT:USDT`、`ETH/USDT:USDT` 两个 USDT 线性永续合约。
2. 固定 one-way/net position mode、isolated margin 和 2x leverage；不支持运行时自动调整。
3. 建立 mark/index/funding、funding ledger、maintenance margin、liquidation price/distance 的版本化契约。
4. 建立 `crypto_perpetual_24x7` 的生产风险门禁：数据缺失/过期、模式不匹配、reconciliation 未完成或连接异常时禁止扩大风险，只保留经明确验证的 reduce-only 路径。
5. 让 backtest、simulation 和 Paper 对相同价格、fee、funding、contract multiplier 和 liquidation fixture 产生一致结果。
6. 完成 adapter certification、风险故障演练和跨 funding boundary 的 72 小时 Paper soak；Live capability 始终关闭。

## 5. 非目标

- cross margin、hedge/long-short mode、inverse/coin-margined contract。
- portfolio margin、multi-currency collateral、自动调杠杆或自动加减 isolated margin。
- 多交易所、最优路由、异常 fallback、Spot/Perpetual 自动互换。
- Production/Live、提现、转账、借币、staking。
- 多腿、期权或现货—永续套利组合执行。
- 把 exchange-native `params` 暴露给 Workflow、前端或普通 Orders API。
- 改写 Phase 4 失败证据或借 Phase 5 顺带修复无关 Legacy 行为。

## 6. 已冻结的产品与风险语义

### 6.1 Instrument identity

平台 identity 固定为：

```json
{
  "schemaVersion": "instrument.v1",
  "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
  "assetClass": "CRYPTO_PERPETUAL",
  "displaySymbol": "BTC/USDT:USDT",
  "venue": "OKX",
  "baseCurrency": "BTC",
  "quoteCurrency": "USDT",
  "settlementCurrency": "USDT",
  "perpetualContractKind": "LINEAR",
  "contractMultiplier": "<from-approved-market-metadata>",
  "tickSize": "<from-approved-market-metadata>",
  "quantityStep": "1",
  "minimumQuantity": "<from-approved-market-metadata>",
  "minimumNotional": "<derived-and-validated>",
  "tradingCalendarId": "CRYPTO_24X7",
  "valuationPolicyId": "crypto.perpetual.linear.usdt.v1",
  "metadataVersion": 1
}
```

Broker binding 使用统一 adapter identity + 独立 target identity：

```json
{
  "executionTargetId": "okx-perpetual-demo-paper-1",
  "marketDataTargetId": "okx-perpetual-demo-market-1",
  "adapterId": "ccxt_crypto",
  "brokerSymbol": "BTC/USDT:USDT",
  "nativeInstrumentId": "BTC-USDT-SWAP"
}
```

`quantityDecimal` 对本阶段永续明确表示**合约数量**，不是 BTC/ETH base quantity；必须按 `contractMultiplier` 转为 base exposure。数量步长和最小数量由 broker metadata 的 `lotSz`/`minSz` 决定，并允许交易所明确提供的小数 contract step（OKX 当前 BTC/ETH USDT swap 均为 `0.01`）。所有 notional、PnL、margin、fee 和 funding 计算都必须使用 Decimal：

```text
baseExposure = signedContracts * contractMultiplier
notionalUsdt = abs(baseExposure) * markPrice
unrealizedPnlUsdt = signedContracts * contractMultiplier * (markPrice - averageEntryPrice)
```

任何无法证明 `linear=true`、`swap=true`、`settle=USDT`、contract size 或 quantity unit 的 market metadata 都不得进入 allowlist。

### 6.2 Position、margin 和 leverage

- Position mode：`ONE_WAY`，对应 OKX `net_mode` / CCXT `hedged=false`。
- Margin mode：`ISOLATED`，每个 order 明确编译 `tdMode=isolated`。
- Leverage：固定 `2`；管理员配置与 broker 实际值必须一致。Phase 5 不提供策略级、Workflow 级或订单级 leverage。
- Leverage 只能在无 open order、净持仓为零、完整 reconciliation PASS 时由管理员设置；不提供自动修复。启动发现不是 2x 时 readiness=`blocked_mode_mismatch`。
- 持仓数量为有符号 net contracts；正数 long，负数 short，零为 flat。
- Adapter 不依赖 CCXT 的成功返回推断模式；启动必须读回 account/position/leverage 状态并建立带时间戳的 readiness snapshot。

OKX 官方文档说明 net/long-short mode 是账户/衍生品模式，isolated/cross 通过订单 `tdMode` 选择，leverage 需要按 instrument family/mode 设置。因此 Phase 5 不能把这些值作为任意订单参数传入；它们只能来自批准的 execution policy。CCXT 提供 `setPositionMode`、`setLeverage`、`fetchLeverage(s)`、positions 和 funding 统一接口，但实现前仍须对固定版本做 OKX Demo capability probe：

- [OKX API v5](https://www.okx.com/docs-v5/en/)
- [OKX account mode and leverage guide](https://www.okx.com/docs-v5/trick_en/)
- [CCXT Manual](https://github.com/ccxt/ccxt/wiki/manual)

### 6.3 Execution policy

新增 `PerpetualExecutionPolicyV1`，至少包含：

```json
{
  "schemaVersion": "perpetual-execution-policy.v1",
  "executionPolicyId": "okx-demo-usdt-perpetual-isolated-2x-v1",
  "executionTargetId": "okx-perpetual-demo-paper-1",
  "positionMode": "ONE_WAY",
  "marginMode": "ISOLATED",
  "leverageDecimal": "2",
  "settlementCurrency": "USDT",
  "allowedInstrumentIds": [
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX"
  ],
  "orderTypes": ["MARKET", "LIMIT"],
  "timeInForce": ["GTC", "IOC"],
  "live": false
}
```

普通 API/Workflow 只能引用 `executionPolicyId`，不能提交 `tdMode`、`posSide`、`lever`、`ccy` 或其他 native params。Adapter 在 one-way 模式固定 `posSide=net`（若 OKX endpoint 要求）并拒绝所有冲突字段。

`reduceOnly=true` 必须同时满足 `positionEffect=CLOSE`。OMS 在 broker 调用前用最新 broker position 做 conservative projection，保证订单最多把当前 net contracts 降到零，不允许过量反转；Adapter 再做第二层校验。网络或 position snapshot 不确定时，只有数量不超过最后已确认持仓且由人工启用的 emergency reduce-only 可继续。

### 6.4 Market data contracts

沿用 `MarketDataEnvelopeV2` 的独立对象，不把以下数据伪装成 bar/ticker：

| 对象 | schema | 必填字段 | risk-increasing freshness |
| --- | --- | --- | ---: |
| mark | `market-data.mark.v1` | `markPriceDecimal` | 5 秒 |
| index | `market-data.index.v1` | `indexPriceDecimal` | 10 秒 |
| funding | `market-data.funding.v1` | `fundingRateDecimal`、`nextFundingTime` | availableAt 60 秒；nextFundingTime 必须未来且合理 |

每个 envelope 必须携带 instrument、marketDataTarget、source、eventTime、availableAt、observedAt、sequence 和 metadata hash。WebSocket 为主，REST 仅用于启动、重连 reconciliation 和低频校验；不以高频 polling 冒充流。

`funding` 的 eventTime/nextFundingTime 由交易所提供，不能硬编码永远 8 小时。历史 backtest 数据必须保存实际 interval 和 rate。mark/index/funding 任一缺失、clock inversion、metadata mismatch 或超过 freshness 时，risk-increasing decision=`BLOCK`；符合数量边界的 reduce-only 可为 `ALLOW_REDUCE_ONLY`。

### 6.5 Position risk contract

在 `BrokerPositionV2` 之外新增 `PerpetualPositionRiskV1`，避免破坏 V2 兼容性：

- accountId、executionTargetId、instrumentId、positionGroupId。
- signedContractsDecimal、baseExposureDecimal。
- averageEntryPriceDecimal、markPriceDecimal、indexPriceDecimal。
- leverageDecimal、marginMode、positionMode。
- initialMarginDecimal、maintenanceMarginDecimal、marginRatioDecimal。
- liquidationPriceDecimal、liquidationDistanceDecimal。
- unrealizedPnlDecimal、settlementCurrency。
- maintenanceTierId/metadataVersion。
- eventTime、availableAt、reconciledAt。

本阶段不声称本地 liquidation price 能完全复制 broker。安全判定同时保留 broker-reported liquidation price 与本地 stress estimate；字段缺失或相互矛盾时禁止扩大风险。`liquidationDistance = abs(mark-liquidation)/mark`，非零 position 缺少 liquidation price 时 readiness blocked。

默认门槛：

- liquidation distance `<= 20%`：禁止新开/加仓，仅 reduce-only。
- maintenance margin ratio 达到管理员批准的 stop threshold：仅 reduce-only。
- mark/index 偏离超过 instrument policy 阈值：停止扩大，记录异常，不自动选择另一价格源。
- 断线、reconciliation lag、funding ledger gap、position mode mismatch：仅 reduce-only 或完全 blocked，按可证明状态选择更保守结果。

阈值在代码中由版本化 risk policy 提供，前端和 Workflow 不能覆盖。

### 6.6 Funding ledger

新增 `FundingLedgerEntryV1`：

- `fundingEntryId`：平台稳定 ID。
- `brokerLedgerId`：OKX bill/ledger identity。
- accountId、executionTargetId、instrumentId、positionGroupId。
- signedContractsDecimal、markNotionalDecimal、fundingRateDecimal。
- amountDecimal、currency（USDT）。
- eventTime、availableAt、reconciledAt。
- source=`BROKER_ACTUAL|SIMULATION|BACKTEST`。

数据库唯一键为 `(execution_target_id, broker_ledger_id)`；重复/乱序事件幂等合并。Paper 以 broker actual ledger 为权威，本地 expected amount 只做 diff。无法把 funding entry 关联到 instrument/position window、符号方向错误或金额超过容差时 readiness blocked。

## 7. 服务拓扑和调用方向

根据 2026-08-15 用户范围澄清，冻结为：同一 OKX broker 的 Spot 与 Perpetual 必须由**同一个 `ccxt_crypto` adapter 和同一个 Runner profile**承载。二者共享 adapter/credential boundary，但 execution target、market-data target、reconciliation generation、cache、cursor 与 risk state 必须严格隔离。

```text
Strategy/Spec
  -> OrderIntent (explicit CRYPTO_PERPETUAL instrument + target)
  -> Orders Service
  -> Risk Service / crypto_perpetual_24x7 gate
  -> BrokerOrderRequestV2 + approved executionPolicyId
  -> broker-runner / ccxt_crypto profile
  -> ccxt_crypto adapter / perpetual internal context
  -> OKX Demo SWAP
```

行情方向：

```text
OKX Demo public mark/index/funding
  -> ccxt_crypto perpetual internal context
  -> target-scoped MarketDataEnvelopeV2
  -> Market Data Service cache/event
  -> Risk Service freshness + valuation
  -> Strategy/Simulation read model
```

不得自动 fallback 到 Spot target、IBKR、Sim 或其他 target。`ccxt_crypto` 的 Perpetual internal context 不可用时明确失败。

## 8. 文件级修改范围

### 8.1 Shared SDK

| 路径 | 修改 |
| --- | --- |
| `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/` | 新增 execution policy、position risk、funding ledger DTO；保持现有 V2 DTO 向后兼容 |
| `.../multi_asset_market_data.py` | 收紧 funding freshness/clock/nextFundingTime validation；不改变 Spot 对象 |
| `.../risk_domains.py` | 将 structural registry 接入版本化 perpetual risk policy，并补充 reduce-only decision tests |
| `.../single_asset_oms.py` / portfolio projection | 增加有符号 net-contract 与 reduce-only conservative projection |
| Shared SDK tests/fixtures | BTC/ETH linear perpetual、funding、margin tier、liquidation 和 stale-data golden fixtures |

### 8.2 Adapter 仓库

| 路径 | 修改 |
| --- | --- |
| `adapters/packages/ccxt-crypto/` | 单一公开 adapter；新增内部 perpetual settings/client/mapping/quantizer/streams/reconciliation/funding policy |
| adapter `pyproject.toml`/lock | 固定经 spike 批准的 CCXT 版本和 wheel hash；不得无界升级 |
| adapter tests | Demo host、linear swap metadata、mode/leverage、reduce-only、positions、funding、reconnect、secret boundary |

`ccxt-crypto` 是唯一公开 adapter entrypoint，并在同一 credential boundary 内组合 target-isolated Spot context 与内部 Perpetual context；内部 Perpetual package 不注册第二个 adapter/profile/Runner。两类 context 的 mapping、reconciliation、generation、cache、cursor 与 readiness 不能互相回退或推断。公共 mapping helper 只有在不携带 profile 状态且经契约测试后才可提取。

### 8.3 主仓库

| 路径 | 修改 |
| --- | --- |
| `src/orders/service.py` | 按显式 assetClass/instrument/target 编译 perpetual V2 order；禁止 active-adapter 推断为 Spot |
| `src/orders/models.py`、`repository.py` | 双写 execution policy、reduce-only、position effect、margin/leverage 审计字段 |
| `src/market_data/service.py` | target-aware mark/index/funding 订阅、缓存、freshness 和恢复 |
| `src/risk_service/` | 新增 perpetual evaluator、24/7 domain state、position/margin/liquidation/funding gate |
| simulation/backtest runtime | funding event ledger、maker/taker fee、contract multiplier、quantization、liquidation constraint |
| `src/broker_runner/` | 统一 profile/instance readiness、target-scoped V2 risk/funding endpoints/events；保持单进程单 adapter 原则 |
| `data/algo_trader.sql` + approved migration | additive OMS 字段、funding ledger、必要索引 |
| `config/*.env.example`、env generator | 只加非 secret perpetual 配置说明；secret 仍来自 Runner 专属 env/store |
| `scripts/validation/phase5_*` | capability probe、mode gate、fault drill、funding reconciliation、72h soak、log audit |
| `tests/` | unit/contract/integration/regression/failure/performance/security |

### 8.4 Frontend

只展示后端提供的安全摘要：Paper、one-way、isolated、2x、target readiness、mark freshness、liquidation distance、funding exposure。前端不发送 native params、不设置 leverage/mode、不展示 secret 或完整管理员配置。短暂结果继续使用 toast；风险阻断显示明确业务原因。

## 9. 数据库、Redis、配置与环境变量

### 9.1 数据库

采用 expand-first：

1. Orders 增加 nullable `execution_policy_id`、`reduce_only`、`position_effect`、`margin_mode`、`leverage_decimal`。
2. 新建 `funding_ledger`，Decimal 使用足够精度的定点列或规范字符串列，禁止 float。
3. 唯一键 `(execution_target_id, broker_ledger_id)`，另建 `(account_id, instrument_id, event_time)` 查询索引。
4. 可选 `perpetual_risk_snapshots` 只在审核确认需要历史审计时建立；实时 gate 不以数据库历史替代新鲜数据。
5. 先 schema、再双写、再启读；rollback 保留 additive schema，不做破坏性 down migration。

### 9.2 Redis/event identity

- Reconciliation：`broker:reconciliation:okx-perpetual-demo-paper-1:{cursor,generation}`。
- Market Data V2 identity 必须包含 marketDataTargetId、instrumentId、objectType、sequence。
- Funding ledger cursor 必须 target-scoped，不能与 Spot trade cursor 共用。
- risk state key 必须包含 riskDomainId + accountId + instrumentId + executionTargetId。
- TTL 到期即视为 stale，不允许沿用最后值扩大风险。

### 9.3 非 secret 配置

```text
BROKER_ADAPTER_ID=ccxt_crypto
BROKER_ENVIRONMENT=PAPER
OKX_SANDBOX=true
OKX_LIVE=false
PERPETUAL_EXECUTION_TARGET_ID=okx-perpetual-demo-paper-1
PERPETUAL_MARKET_DATA_TARGET_ID=okx-perpetual-demo-market-1
PERPETUAL_ALLOWED_SYMBOLS=BTC/USDT:USDT,ETH/USDT:USDT
PERPETUAL_POSITION_MODE=ONE_WAY
PERPETUAL_MARGIN_MODE=ISOLATED
PERPETUAL_FIXED_LEVERAGE=2
PERPETUAL_MAX_MARK_AGE_SECONDS=5
PERPETUAL_MAX_INDEX_AGE_SECONDS=10
PERPETUAL_MAX_FUNDING_AVAILABLE_AGE_SECONDS=60
PERPETUAL_LIQUIDATION_DISTANCE_BLOCK=0.20
PERPETUAL_LIVE_ENABLED=false
```

API key、secret、passphrase 不出现在文档、数据库 config、普通 API、Workflow 或前端。Spot 与 Perpetual 使用统一 `ccxt_crypto` credential boundary；key 必须是 OKX Demo、禁止 withdraw/transfer，且不得用于 Production/Live。

## 10. 开发顺序与并行边界

核心风险语义串行：

1. 冻结 DTO、quantity unit、position/margin/funding/liquidation contract 和 SQL migration。
2. 实现 Shared SDK 24/7 risk gate、Decimal valuation 和 deterministic fixtures。
3. 实现 perpetual Adapter 的只读 metadata、mark/index/funding、position/mode/leverage 和 reconciliation。
4. 接入 Market Data 与 Risk，只读运行并完成 freshness/fault tests。
5. 接入 Orders V2、reduce-only projection 和 funding ledger。
6. 接入 backtest/simulation parity。
7. 完成端到端 Paper canary、故障演练和 72 小时 soak。

协议冻结后可并行的工作仅限：

- 公共行情采集与历史 funding 数据 fixture。
- Adapter deterministic tests 与 backtest fixture 实现。
- 监控面板和脱敏审计。

不得并行修改同一 risk decision state machine；risk domain 未启用前不得开启订单 mutation。

## 11. Feature gate、canary 与切换

能力由真实安装、binding、connection、mode、reconciliation 和数据 freshness 决定，不使用只为测试绕过 readiness 的 feature flags。业务门禁分级：

1. 未绑定：adapter 安装但 target 不对任何 deployment 可见。
2. Public read-only：mark/index/funding。
3. Private read-only：account、positions、mode/leverage、funding ledger、reconciliation。
4. Reduce-only certified：离线和受控 Paper 路径证明，只允许降低已有风险。
5. Single-deployment canary：每次一个 instrument、一个最小 isolated position，开仓后立即 reduce-only 归零。
6. Paper soak：零人工/策略 mutation 或经审核的固定小仓位，连续 72 小时并跨至少 6 个实际 funding boundary。

每级扩大都在 `phase-5-review.md` 或独立部署记录中写入 reviewer、UTC、artifact digest、target、account alias、instrument、最大 notional 和结论。任何 gate 失败不得自动进入下一级。

## 12. 验证计划

### 12.1 Unit/schema

- Instrument identity、linear/settlement/contract multiplier、Decimal round-trip。
- signed contract position、notional/PnL/margin/funding 符号。
- quantity/tick/minimum、leverage tier 边界。
- reduce-only 不越零、不反向。
- mark/index/funding clock、freshness、metadata hash。
- liquidation distance、maintenance margin、stress fixtures。

### 12.2 Contract/adapter certification

- manifest 只声明 Paper + `CRYPTO_PERPETUAL`，Live=false。
- BTC/ETH market 必须 swap/linear/USDT-settled/active。
- one-way/isolated/2x readback；不匹配 readiness blocked。
- Market、Limit、Cancel、partial fill、reduce-only、positions、balances、funding ledger。
- WebSocket reconnect 后先 REST reconciliation。
- duplicate/out-of-order order/fill/funding 幂等。
- CCXT 方法存在不等于 capability PASS；每个目标 endpoint 必须有 OKX Demo probe。

### 12.3 Integration/regression

- signal -> intent -> risk -> V2 order -> fill -> signed position -> PnL -> funding -> reduce-only close。
- 同 native order/ledger id 在 Spot 与 Perpetual target 不冲突。
- Legacy IBKR/Sim、Alpaca、Crypto Spot 套件保持通过。
- Spot profile/secret/channel/reconciliation 不接收 Perpetual 事件。
- Strategy Studio graph 仍以 `execution.trade_signal_batch` 发布，普通 Workflow 无 native params。

### 12.4 Failure/security/performance

- mark/index/funding stale/missing、clock skew、metadata change。
- private/public WS 断线、REST timeout、Redis/DB 短暂不可用、Runner generation change。
- mode/leverage drift、unexpected cross/hedged position、unexplained funding、liquidation price 缺失。
- 断线期间风险扩大请求全部拒绝；恢复后先 reconciliation。
- 精确日志窗口 secret/header/signature/native signed material 为零。
- two-symbol reconciliation <30 秒；mark/index event lag 和 rate limit 符合 runbook budget。
- 72 小时 soak 无 unknown order、unexplained fill/funding/position/margin drift。

## 13. 安全、权限与审计

- Demo key 仅需 Read + Trade；withdraw/transfer 不可用，并保留控制台或 API 权限证据。
- 不允许 Production host；startup 同时验证 sandbox、Demo header、environment 和 target identity。
- account mode/leverage 设置是管理员 mutation，需要独立批准和审计；策略无权调用。
- 每个 order/fill/funding/mode/readiness/reconciliation 事件含 target 和 correlation id，不含完整原生响应或 secret。
- 外部手工 position/funding adjustment 必须被 reconciliation 识别；不允许静默吸收到策略持仓。

## 14. 部署、监控与回滚

部署顺序：additive schema -> Shared SDK/consumer 兼容代码 -> 统一 Runner（Perpetual target 未绑定）-> public read -> private read -> risk gate -> reduce-only certification -> single canary。容器 start/stop/restart 只能由 service-watchdog action 执行。

关键监控：

- target readiness/generation、mode/leverage mismatch。
- mark/index/funding freshness、sequence gap、clock skew。
- liquidation distance、margin ratio、maintenance tier、ADL indicator（若可得）。
- funding expected/actual diff、ledger lag/duplicate。
- order/fill/position reconciliation lag 和 drift。
- rejected risk-increasing/reduce-only counts、原因和 target。

回滚：

1. 禁止所有新开/加仓。
2. 撤销 risk-increasing open orders。
3. 保持 Runner、行情、私有流和 reconciliation 在线。
4. 人工确认后使用受控 reduce-only 将 Paper positions 归零；不能直接停止服务遗留持仓。
5. 完整 reconciliation，确认 open orders/positions/funding ledger。
6. 解除 Perpetual target 的 deployment binding；不停止仍承载 Spot 的统一 Runner。
7. 撤销 Demo key；保留 additive schema、订单和审计证据。

## 15. 已知风险与停止条件

| 风险 | 处理 |
| --- | --- |
| Phase 4 soak 例外掩盖非网络问题 | Phase 5 不继承 PASS；自己的所有 gate 从零执行，出现 drift 即停止 |
| contract quantity/base quantity 混淆 | quantity 明确为 contracts，metadata + multiplier golden tests |
| account mode 是共享设置 | 使用独立 Demo sub-account；启动读回，不自动修复 |
| liquidation price 与本地模型不同 | broker 值 + 本地 stress 双轨，冲突时 fail closed |
| funding interval/amount变化 | 读取实际 interval/ledger，不硬编码 8h |
| Spot/Perpetual target 串线 | 单 adapter 下独立 execution/market target、reconciliation/cache/cursor/risk key 与 identity tests |
| 断线时平仓也不可证明 | conservative last reconciled quantity + 明确 emergency reduce-only；否则完全 blocked |
| CCXT 升级改变 mapping | 固定版本/hash，升级单独审核和重新 certification |

项目级停止条件沿用总体方案，并增加：

- 非零 position 缺少 liquidation price/maintenance margin。
- broker mode、margin 或 leverage 与 policy 不一致。
- funding ledger 无法关联、符号相反或金额超容差。
- reduce-only 订单可能越零或反向。
- Perpetual 事件进入 Spot target/channel/account。
- Live/Production host、capability 或 credential 被启用。

## 16. 审核人需要明确选择

本设计建议以下结论，需在 review 文档逐项批准或修改：

1. 接受 Phase 4 网络失败准入例外，但不改写 Phase 4 证据。
2. OKX Demo only；BTC/ETH USDT linear perpetual only。
3. 单一 `ccxt_crypto` adapter + 单一 Runner profile；内部 Spot/Perpetual target 与状态严格隔离。
4. one-way/net + isolated + 固定 2x leverage。
5. V2 `quantityDecimal` 表示合约张数。
6. mark/index/funding freshness 为 5s/10s/60s available age。
7. liquidation distance <=20% 时只允许 reduce-only。
8. Phase 5 soak 连续 72 小时并跨至少 6 个实际 funding boundary。
9. 本次批准不自动授权账户 mode/leverage mutation、部署或订单 canary；各 gate 另行确认。
