# Phase 4：Crypto Spot Paper Adapter 设计方案

> 2026-08-11 运行时修订：四个 Phase 4 测试 feature flags 已删除。安装完成且
> OKX Demo 三元凭据完整的 profile 直接使用真实公共、私有和订单契约；readiness
> 由连接与 reconciliation 状态产生，不再由测试门禁开关产生。

## 1. 文档信息

| 项目 | 内容 |
| --- | --- |
| 状态 | `UNDER_REVIEW` |
| 阶段 | Phase 4 — Crypto Spot Paper Adapter |
| 设计基线 | `algo-trader/main@445a0e030e1c920c44970e853aa9e5c3c6bcc494` |
| Shared SDK 基线 | `ati-shared-sdk/main@9c205f9`（工作区符号链接实际版本） |
| 基线日期 | 2026-08-09 |
| 设计分支 | `codex/phase-4-crypto-spot-paper-design` |
| 目标统一库 | `ccxt==4.5.56`，包含 Python async/CCXT Pro 使用面 |
| 首个目标环境 | OKX Demo Trading（Spot） |
| 首批资产 | `BTC/USDT`、`ETH/USDT` 现货 |
| 执行模式 | Paper/Demo only；Live 永久关闭 |

本文档是开发前设计，不授权实现、安装依赖、连接私有账户、写入 Redis/数据库、部署容器或提交 Paper 订单。只有 `phase-4-review.md` 完整记录人工 `APPROVED` 和批准的设计 commit 后，才允许开始 Phase 4 开发。

## 2. 覆盖面确认与启动结论

按用户确认，Phase 0–3 已在其他任务完成。本次只做整体代码覆盖确认，不重复逐项验收。当前代码已经具备 Phase 4 所需的主要接缝：

- Shared SDK 已有 `InstrumentRefV1`、`InstrumentBindingSnapshotV1`、显式 execution/market-data target 和稳定 metadata version。
- Shared SDK 已有 broker-neutral Decimal OMS DTO、组合 broker identity、订单/成交/余额/持仓和 reconciliation 契约。
- Shared SDK 已有以 `instrumentId` 为身份的多资产行情对象、freshness 校验和 `crypto_spot_24x7` risk domain。
- 主仓库已有动态 adapter entrypoint、allowlisted profile registry、manifest/capability、单进程单 adapter 生命周期和 adapter-neutral 持久化标识。
- Strategy Spec 已有统一运行时 shadow、显式 instrument/target 和 Decimal order intent 的测试覆盖。

部分 Phase 0–3 代码采用统一运行时的后续命名，而不是总体方案中的逐字类名；Phase 4 以契约语义和 fail-closed 行为为准。开始开发前必须把本分支 rebase 到人工指定的 Phase 0–3 最终集成 commit，并确认上述公共契约没有发生不兼容变化；这属于基线确认，不重新打开 Phase 0–3 设计。

结论：**可以进入 Phase 4 设计审核，尚不可以开始 Phase 4 代码开发。**

## 3. 阶段目标

1. 在 OKX Demo Trading 上提供首个 Crypto Spot Paper adapter，证明 V2 instrument、OMS、market data、risk domain 和显式 target 可以形成闭环。
2. 只支持 `BTC/USDT`、`ETH/USDT`，只支持 Market、Limit GTC、Cancel。
3. 同时支持公共行情与私有订单、成交、余额更新；WebSocket 丢失时通过 REST reconciliation 恢复。
4. 所有价格、数量、余额、手续费和成本以十进制字符串/`Decimal` 处理。
5. 将 Crypto 作为原有 `broker-runner-service` 的 allowlisted profile 接入，并以 target、account、secret 和限速边界隔离；不新增 Runner 服务。
6. 完成 adapter certification、故障演练和至少 48 小时 Paper soak；整个阶段不具备 Live capability。

## 4. 非目标

- OKX Production Trading、真实资金或任何自动关闭 simulated-trading 标记的行为。
- Margin、借币、提现、充值、转账、staking、现货杠杆。
- 永续、交割、期权、杠杆代币或其他非 Spot market。
- OCO、iceberg、stop、stop-limit、IOC、FOK、post-only、quote-order-quantity。
- 跨交易所路由、订单拆分、smart order routing 或异常时 fallback。
- 允许 Workflow、前端或普通 API 传递 CCXT/OKX native params。
- 新建 Crypto 专用 Runner service、container、port、Watchdog target 或启动脚本逻辑服务。
- 在本阶段重构 Legacy 股票/期货链路。

## 5. 统一库和目标环境选择

### 5.1 版本冻结

建议固定 `ccxt==4.5.56`，不使用范围版本。该版本对应设计时官方 GitHub Releases 中的最新稳定发布。实现阶段必须：

1. 在 lock/SBOM 中记录准确 wheel 版本、SHA-256、许可证和传递依赖。
2. 在构建镜像内验证 `ccxt.__version__ == "4.5.56"`。
3. 验证 `import ccxt.pro as ccxtpro`、`ccxtpro.okx` 和本方案要求的 `exchange.has` capability。
4. 任何 CCXT 升级都走独立 PR，重新执行 deterministic fixtures、OKX Demo capability probe 和至少 4 小时观察；不能在 Phase 4 实现中使用无上限升级。

选择理由：CCXT 提供统一 async REST 交易接口和 CCXT Pro WebSocket 接口，可以把交易所差异封装在 adapter 内；现有系统无需在 Orders、Risk 或 Strategy 中导入 CCXT。

### 5.2 目标 exchange capability matrix

首个平台只选择 OKX Demo Trading，不把统一库声明等同于交易所支持。下表每项都必须由实现阶段的启动 probe 和独立 contract test 证明；`exchange.has` 缺失或实际调用不符合契约时 readiness 为 blocked。

| 能力 | CCXT/Pro 方法 | OKX Demo Spot 用途 | Phase 4 判定 |
| --- | --- | --- | --- |
| 市场元数据 | `load_markets` | symbol、precision、limits；与 `/api/v5/public/instruments?instType=SPOT` 对照 | 必需 |
| 服务时间 | `fetch_time` | clock skew/签名窗口检查 | 必需 |
| ticker | `fetch_ticker` / `watch_ticker` | mark-to-market、market order min-notional 验证 | 必需 |
| bars/trades | `fetch_ohlcv`、`watch_ohlcv`/`watch_trades` | 公共行情与 V2 market-data event | 必需 |
| Market order | `create_order(..., "market", ...)` | adapter 固定 `tdMode=cash`、`tgtCcy=base_ccy` 的 base-quantity 市价单 | 必需 |
| Limit order | `create_order(..., "limit", ...)` | 仅 GTC | 必需 |
| Cancel | `cancel_order` | 按 broker order id + symbol 撤单 | 必需 |
| 单笔订单查询 | `fetch_order` | UNKNOWN/超时恢复 | 必需 |
| 未完成订单 | `fetch_open_orders` | 启动与周期 reconciliation | 必需 |
| 历史订单 | `fetch_closed_orders` 或受控的 order query 组合 | 状态补全；不得静默缺失 | 必需，允许经过审核的 REST 组合实现 |
| 成交 | `fetch_my_trades` / `watch_my_trades` | fill、fee、execution id | 必需 |
| 余额 | `fetch_balance` / `watch_balance` | free/used/total 多币种余额 | 必需 |
| 私有订单流 | `watch_orders` | OKX orders channel 映射 | 必需 |
| 提现/转账 | 任意 withdraw/transfer 方法 | 不调用、不暴露 | 明确禁止 |
| Margin/derivative | 任意 margin/swap/future 方法 | 不加载为可交易 universe | 明确禁止 |

如果 OKX Demo 私有 WebSocket 在固定 CCXT 版本上不能稳定通过认证、订单、成交和余额 certification，Phase 4 停止在公共行情只读状态；不得用高频 REST polling 冒充私有流完成门禁，也不得改投 Production Trading。

### 5.3 Demo/Sandbox 强制条件

- exchange id 固定为 `okx`，`defaultType=spot`，账户模式固定为 OKX Spot mode。
- 创建 exchange 后、调用任何其他方法前，立即执行 `set_sandbox_mode(True)`。固定 CCXT 版本必须因此设置 `sandboxMode=true` 和 REST header `x-simulated-trading: 1`。
- OKX Demo REST 与 Production 可以使用相同 host；因此 host allowlist 不是充分条件。每个 REST 请求必须同时满足 host 属于 `www.okx.com`/`openapi.okx.com` 审核 allowlist，且 `x-simulated-trading` 精确为 `1`。
- Public/Private/Business WebSocket host 必须属于 `wspap.okx.com`；出现 `ws.okx.com` 时 readiness blocked。
- 启动时审计 CCXT 解析后的 REST/WS host、sandboxMode 和 simulated header（只记录布尔判定，不记录认证 header）。任何一项不满足时禁止所有 private/mutation 调用。
- Demo API key、secret、passphrase 与 OKX Production key 不可混用；配置中必须显式 `SANDBOX=true`、`LIVE=false`。
- adapter 固定生成 `tdMode=cash`；不得启用 margin、spot borrow、multi-currency margin 或 portfolio margin。
- Demo 数据可能被平台调整或重置。发现账户 generation、订单历史或余额出现无法解释的整体变化时，暂停交易并要求人工接受新的 reconciliation baseline。

## 6. Canonical instrument 与 binding

首批固定两个 instrument：

| instrumentId | assetClass | displaySymbol | venue | brokerSymbol | nativeInstrumentId |
| --- | --- | --- | --- | --- | --- |
| `crypto-spot:BTC-USDT:OKX` | `CRYPTO_SPOT` | `BTC/USDT` | `OKX` | `BTC/USDT` | `BTC-USDT` |
| `crypto-spot:ETH-USDT:OKX` | `CRYPTO_SPOT` | `ETH/USDT` | `OKX` | `ETH/USDT` | `ETH-USDT` |

固定 binding：

```text
executionTargetId = okx-spot-demo-paper-1
marketDataTargetId = okx-spot-demo-market-1
riskDomainId = crypto_spot_24x7
adapterId = ccxt_crypto
serviceRegistryName = broker-runner
redisChannelPrefix = broker_runner
```

metadata 来源为 OKX Demo/Public `GET /api/v5/public/instruments?instType=SPOT`、账户可交易 instruments 和 CCXT normalized market。平台 fixture 保存经过规范化的：

- `tickSz`、`lotSz`、`minSz`、`maxLmtSz`、`maxMktSz`。
- `state`、`listTime`、`contTdSwTime` 和 `upcChg` 中即将生效的 tick/min-size 变化。
- base/quote currency、`instType=SPOT`、账户可交易状态和允许 order types。
- OKX 未提供明确 exchange min-notional 时，平台额外应用审核的 `minimumNotional=5 USDT`，该值属于风险/执行 policy，不伪装成交易所 metadata。

`metadataVersion=1` 对应审核后的首个规范化快照。每次启动计算 metadata hash：

- 完全一致：readiness 可继续。
- 仅非交易语义字段变化：记录 diff，不改变 version。
- tick、lot、min/max size、upcoming change、instrument state 或 order type 变化：readiness blocked；人工审核新 fixture 并递增 metadata version 后才能恢复。
- metadata 获取失败或过期：禁止下单；允许经过明确验证的 cancel/reduce exposure 操作。

不得使用 `BTC-USDT`、CCXT symbol 或 OKX `instId` 代替平台 `instrumentId`。

## 7. Adapter 结构与文件级范围

采用 adapters 仓库中的独立、显式 allowlist 的 `ccxt_crypto` package，保持 CCXT 依赖只存在于该 package：

```text
adapters/packages/ccxt-crypto/
  __init__.py
  adapter.py
  client.py
  mapping.py
  quantizer.py
  reconciliation.py
  cost_policy.py
  errors.py
```

预计修改范围：

| 文件/目录 | 设计变更 |
| --- | --- |
| `adapters/packages/ccxt-crypto/` | 独立 package；精确固定 CCXT，封装 mapping、quantizer、stream、reconciliation、fee policy |
| `src/broker_runner/profile_registry.py` | allowlist `ccxt_crypto`，environment 固定 `PAPER` |
| `src/broker_runner/profile_settings.py` | 严格解析 `BROKER_RUNNER_CCXT_CRYPTO_*`，secret 不进入 view |
| `src/broker_runner/settings.py` | 仅增加 Crypto profile 所需非 secret settings 接缝；不改变 Legacy default |
| `src/broker_runner/application.py` 或 Phase 2 已有 V2 router | 只做 adapter-neutral V2 绑定，不增加交易所分支 |
| `config/broker_runner_service.env.example` | 仅非 secret 示例和空 secret 变量 |
| `scripts/env/generate_broker_runner_env.py` | 继续生成原有 Runner env；不输出 secret 到 stdout |
| `scripts/run/backend.sh` | 保持原有 `broker_runner` 逻辑服务，不新增依赖项 |
| `docker/Dockerfile.broker_runner` | 在原有 Runner 镜像中安装独立 adapter package |
| `docker/docker-compose.yml` | 保持单一 `broker-runner-service` 拓扑，不新增容器或依赖 |
| `tests/broker_runner/` | adapter、profile、V2 mapping、reconciliation、secret redaction 测试 |
| `tests/fixtures/crypto_spot/` | 审核后的脱敏 OKX instruments/order/trade/balance/WS fixtures |
| Strategy/Simulation cost fixture | 增加版本化 Crypto Spot fee/slippage policy，不导入 CCXT |

若 Phase 0–3 最终集成已经把上述接缝移动到其他文件，实现时允许按实际位置调整，但必须在 PR 中提供“设计文件 → 实际文件”的一一映射。禁止为了接入 CCXT 在 Orders、Risk、Strategy 或 Workflow 中增加 OKX/CCXT import。

## 8. Broker V2 映射

### 8.1 下单

输入只接受 `BrokerOrderRequestV2` 和经过 binding snapshot 解析的 `InstrumentRefV1`。adapter 校验：

1. `executionTargetId` 精确等于本 Runner target。
2. instrument 在两项 allowlist 中，asset class 为 `CRYPTO_SPOT`，metadata version/hash 当前有效。
3. `reduceOnly=false`；Spot 不接受伪造 reduce-only。卖单不得超过 `AVAILABLE` base balance；账户负债/借币必须为零。
4. order type 仅 `MARKET`、`LIMIT`；Limit 仅 `GTC`。
5. `positionEffect=AUTO`；不接受 margin/short 语义。adapter 固定生成 `tdMode=cash`。
6. `clientOrderId` 规范化为 OKX `clOrdId` 允许的字符与长度；完整平台 ID 保存在 OMS，native client id 使用稳定 hash+前缀，映射可逆查询。
7. Market order 固定生成 `tgtCcy=base_ccy`；Limit order 的 `sz` 天然使用 base currency。不得使用 OKX 默认的 quote-currency buy-market 语义。
8. adapter native params 由固定 execution policy 生成；请求中的未知 params 一律拒绝。

Market order 始终用 base asset `amount`，并显式使用 `tgtCcy=base_ccy`，确保 V2 `quantityDecimal` 语义不随 side 改变。任何 OKX `50004`/网络 timeout/5xx 都返回 UNKNOWN/PENDING_RECONCILIATION，不立即用同一或新 client id 重提；先按 `clOrdId`/`ordId` 和私有流 reconciliation。

### 8.2 状态和成交

状态映射：

| OKX/CCXT | Broker V2 |
| --- | --- |
| `live` / `open` | `SUBMITTED` |
| `partially_filled` | `PARTIALLY_FILLED` |
| `filled` / `closed` | `FILLED` |
| `canceled` / `canceled` | `CANCELLED` |
| 下单响应 `sCode != 0` 且未生成 `ordId` | `REJECTED` |
| 交易所明确的 expired/terminal cancel reason | `EXPIRED` 或 `CANCELLED`，按批准 mapping |
| 缺失、冲突或未知 | 不猜测；进入 reconciliation 并阻止扩大风险 |

唯一身份：

```text
order key = (executionTargetId, brokerOrderId)
fill key = (executionTargetId, brokerExecutionId/tradeId)
```

同一事件可重复到达；consumer 和 adapter mapping 都必须幂等。累计成交不得回退，terminal 状态不得被旧事件复活。OKX place/cancel acknowledgement 只表示请求被接受，必须等待 private orders channel 或 REST query 的最终状态后才能标记 terminal。event time 使用交易所 `uTime`/`fillTime`，available/observed time 使用 UTC，并满足统一运行时时钟顺序。

### 8.3 余额与 Spot position

- `BrokerBalanceV2(CASH)` 使用 OKX `cashBal`；`AVAILABLE` 使用 `availBal`；locked/used 由 `frozenBal`/`ordFrozen` 交叉验证，不扩展 V2 enum。
- 首批只发布 `BTC`、`ETH`、`USDT`。OKB 或其他不在本阶段交易 universe 中的既有资产保留在 OKX，不映射为可交易余额/position，也不阻断 Adapter 切换。
- Spot position 以 instrument 的 base asset total 表示。已有 BTC/ETH 不要求归零：有已对账 fills 时使用成交成本；没有本系统成交历史时，以首次只读探测的最新价建立 `external-asset-baseline` 估值基线。该基线只服务于协议投影，不代表税务或用户实际成本。
- `liab`、借币或 margin 相关余额必须为零；否则 readiness blocked。
- 外部余额调整或手工交易必须在 reconciliation/audit 中可见，但资产是否继续持有由用户决定，不得作为 Adapter 切换条件；挂单、部分成交订单和负债仍按各自安全规则处理。

## 9. Price/quantity quantizer

所有输入先转 `Decimal`，禁止 float 参与计算：

- quantity：按 `lotSz` 向零取整，随后校验 `minSz` 及 `maxLmtSz`/`maxMktSz`。
- BUY limit price：按 tick 向下取整；SELL limit price：按 tick 向上取整，保证量化不恶化用户 limit。
- 量化前后值都写 audit；如果变化超过一个 step/tick 或结果为零，拒绝而不是静默修改。
- Limit notional 使用量化后的 `price * quantity`。
- Market notional 使用新鲜度不超过 10 秒的 ask（BUY）或 bid（SELL）做保守估算，并再次依赖交易所最终校验。
- 同时应用 OKX size limits 和平台审核的 `minimumNotional` policy；存在多个约束时取更严格交集。
- metadata stale、ticker stale、字段未识别或 CCXT precision 与 OKX 原生 metadata 冲突时 fail closed。

adapter 不调用 `float()`，传给 CCXT 的 amount/price 使用 canonical decimal string；若固定 CCXT 版本内部接口要求数值，必须通过精度 round-trip 测试证明不丢失，并在 adapter boundary 立即还原字符串。

## 10. 行情设计

公共流只为 allowlist instruments 建立：

- ticker/quote → `market-data.quote.v1`。
- trades → `market-data.trade.v1`。
- OHLCV → `market-data.bars.v1`，只开放审核的 timeframe。

发布 topic/cache 使用既有 V2 identity：

```text
market.v2.ticker.<instrumentId>
market.v2.trade.<instrumentId>
market.v2.bar.<instrumentId>.<timeframe>
market:v2:bars:<instrumentId>:<timeframe>
```

私有流由 `watch_orders`、`watch_my_trades`、`watch_balance` 提供。连接循环必须支持取消、指数退避+jitter、ping/pong 健康检查和 generation id。连接空闲接近 30 秒前主动 ping；每次 generation 变化先做 REST reconciliation，再将 readiness 恢复为 trading-ready。不得假设存在固定 24 小时断线周期。

不得把余额、订单、fee 或私有 payload 发布到公共 market topic。

## 11. Reconciliation

### 11.1 启动顺序

1. 验证 sandbox/live flags 和最终 host allowlist。
2. `load_markets`，验证 allowlist、spot status、filters 和 metadata hash。
3. `fetch_time`，clock skew 超过 1 秒时 blocked；超过 250ms 时 warning。
4. 认证并 `fetch_balance`。
5. 对每个 symbol 获取 open orders、最近 closed orders 和 my trades。
6. 与 OMS 的 `(target, order/fill id)` snapshot 做 deterministic diff。
7. unexplained order/fill/balance/position 为零后启动私有流。
8. 私有流 ready 后再运行一次短窗口 REST reconciliation，成功后设置 trading-ready。

### 11.2 运行期

- 私有流是低延迟来源，REST 是权威补偿来源。
- 每 60 秒轻量 reconciliation；每 15 分钟完整两-symbol reconciliation。
- WS 断线、序列/时间异常、UNKNOWN mutation、队列溢出时立即触发完整 reconciliation。
- reconciliation 任务单飞；重复触发合并，不产生并发扫描风暴。
- REST/WS 冲突时保留两侧原始脱敏证据，按累计成交单调性和 terminal 规则合并；无法确定则 blocked。
- cursor 只存 broker id、时间和 hash，不存 secret/raw signed request。

## 12. Fee 与 execution cost policy

新增 `crypto_spot_okx_demo_v1`：

- 建议初始 maker fee：`0.001`（10 bps）。
- 建议初始 taker fee：`0.0015`（15 bps）。
- backtest/simulation 另加经人工批准的 slippage；Paper 实际 fill 使用交易所回报价格和 fee。
- fill fee currency 允许 base 或 quote；非 BTC/ETH/USDT fee currency 需要新鲜 USDT conversion，否则 PnL/valuation blocked。
- Demo 回报的零 fee 或不现实 fee 不覆盖 simulation policy；二者分别记录 `reportedFee` 与 `policyEstimatedFee` 并产生 diff 指标。
- 启动时使用鉴权后的 account trade-fee 查询记录实际 maker/taker tier；实际费率变化只影响 Paper 回报，不能静默改写已审核的 simulation policy。
- 不假设 OKB discount、VIP tier 或返佣；OKX Demo 自动预置的 OKB 只作为被忽略的平台资产，不得交易、估值或映射为本阶段账户余额。

手续费数值属于本次人工选择项。若审核人不同意 maker 10 bps / taker 15 bps，批准时必须写明替代 policy 值和版本。

## 13. 限速、超时与重试

- `enableRateLimit=true`，REST 最大并发建议 4；所有调用经过 adapter 内单一 limiter。
- limiter 按 OKX endpoint、User ID、Instrument ID 和 sub-account 维度建模；初始硬上限不高于官方值：下单 60 次/2 秒、余额 10 次/2 秒、账户 instruments 20 次/2 秒，sub-account 订单相关总量不高于 1000 次/2 秒。
- OKX `50011` 视为限频：停止非必要读取、bounded exponential backoff+jitter，并记录 endpoint/user/instrument 维度；不得轮换 key/IP 绕过限制。
- 读取操作只对网络错误、`50011` 和明确可重试 5xx 做 bounded exponential backoff+jitter。
- create/cancel mutation 不做盲重试。`50004`、网络超时或 5xx 被视为 execution status unknown，先按 `clOrdId`/`ordId` reconciliation。
- WebSocket 新建连接低于 3 次/秒/IP；每连接 login/subscribe/unsubscribe 总量低于 480 次/小时；每个 sub-account、每个私有 channel 的连接数低于 30。连接空闲接近 30 秒前 ping，受控 generation 重连后完整对账。
- 时间同步误差持续超阈值时禁止 signed mutation。

## 14. 配置、环境变量和 secret

建议配置：

```text
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS=sim,ccxt_crypto
BROKER_RUNNER_DEFAULT_ADAPTER_ID=sim
BROKER_RUNNER_SERVICE_REGISTRY_NAME=broker-runner
BROKER_RUNNER_EVENT_CHANNEL_PREFIX=broker_runner
BROKER_RUNNER_CCXT_CRYPTO_EXCHANGE_ID=okx
BROKER_RUNNER_CCXT_CRYPTO_SANDBOX=true
BROKER_RUNNER_CCXT_CRYPTO_LIVE=false
BROKER_RUNNER_CCXT_CRYPTO_API_KEY=<secret>
BROKER_RUNNER_CCXT_CRYPTO_SECRET=<secret>
BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE=<secret>
BROKER_RUNNER_CCXT_CRYPTO_ALLOWED_SYMBOLS=BTC/USDT,ETH/USDT
BROKER_RUNNER_CCXT_CRYPTO_EXECUTION_TARGET_ID=okx-spot-demo-paper-1
BROKER_RUNNER_CCXT_CRYPTO_MARKET_DATA_TARGET_ID=okx-spot-demo-market-1
BROKER_RUNNER_CCXT_CRYPTO_REST_MAX_CONCURRENCY=4
BROKER_RUNNER_CCXT_CRYPTO_RECONCILE_INTERVAL_SECONDS=60
BROKER_RUNNER_CCXT_CRYPTO_FULL_RECONCILE_INTERVAL_SECONDS=900
BROKER_RUNNER_CCXT_CRYPTO_CLOCK_SKEW_BLOCK_MS=1000
BROKER_RUNNER_CCXT_CRYPTO_TRADING_ENABLED=false
```

`API_KEY`、`SECRET`、`PASSPHRASE` 只存在于原 Runner 的 `ccxt_crypto` profile 专属 secret namespace/env，不与其他 profile 共用，也不写数据库、Redis、Workflow、binding snapshot、普通配置 API、日志或前端。profile view 只显示 `configured=true/false` 和 secret fingerprint 的不可逆短摘要；禁止返回长度、前后缀或原值。

权限门禁：

- Demo API key 必须来自 OKX Demo Trading，允许读取账户和 Spot trade；三元凭据 apiKey/secret/passphrase 均为必需。
- withdraw、transfer、margin 权限必须不可用；账户/API 返回无法证明时需要人工截图/控制台证据。
- 推荐 IP allowlist 和专属 Demo account；账户固定 Spot mode，余额 liabilities 必须为零。
- secret rotation 后 Runner generation 变化并强制完整 reconciliation。

## 15. 服务依赖与调用方向

```text
Strategy/Spec
  -> OrderIntentV2 + binding snapshot
  -> Orders V2 compiler / risk gate
  -> explicit executionTargetId
  -> broker-runner-service (active profile: ccxt_crypto)
  -> ccxt_crypto adapter
  -> CCXT Pro okx sandbox
  -> OKX Demo Trading (Spot)

OKX Demo public/private streams
  -> ccxt_crypto mapping/reconciliation
  -> Broker V2 / Market Data V2 events
  -> Orders / Account / Market Data consumers
```

禁止反向依赖：CCXT 不进入 Orders、Risk、Strategy、Workflow 或前端；adapter 不直接写 OMS 业务表；业务服务不调用 Docker API/CLI。

## 16. 开发流程与合并顺序

核心协议和 reconciliation 必须串行集成，建议顺序：

1. rebase 到人工指定的 Phase 0–3 集成 commit，记录新基线。
2. 固定 CCXT wheel/hash、离线 capability fixture 和 OKX Demo metadata fixture。
3. 实现 profile/settings/secret redaction 与 `TRADING_ENABLED=false` 的只读 adapter lifecycle。
4. 实现 instrument mapping、quantizer、cost policy 和 deterministic REST mapping。
5. 实现公共 WebSocket；完成只读 market-data certification。
6. 实现私有 balance/order/trade stream；此时 mutation 仍关闭。
7. 实现 REST reconciliation、UNKNOWN 恢复、重连 generation 和 readiness gate。
8. 实现 Market/Limit/Cancel mutation；先只运行 mocked tests、离线订单映射校验和鉴权只读 probe。
9. 完成端到端 OKX Demo canary、故障演练和 soak。

在统一 DTO/fixture 冻结后，可并行开发：

- REST mapper 与 private stream mapper。
- quantizer/cost policy 与 deterministic tests。
- metrics/dashboard 与 runbook automation。

必须串行：reconciliation merge、mutation enablement、安全审计、首次 Demo order、扩大 canary。

## 17. Feature flag、shadow、canary 与切换

开关从低到高：

```text
profile installed
  -> PUBLIC_DATA_ENABLED
  -> PRIVATE_READ_ENABLED
  -> RECONCILIATION_READY
  -> TRADING_ENABLED
  -> MARKET_ORDER_ENABLED
```

默认只有 package/profile 可安装，所有业务 binding 为空，`TRADING_ENABLED=false`。

Canary 顺序：

1. 公共行情只读 4 小时。
2. 私有账户只读 4 小时；零 mutation。
3. 离线验证 `tdMode=cash`、`tgtCcy=base_ccy`、`clOrdId`、precision/limits 映射，并仅用鉴权只读 API 验证签名、账户模式、余额、instruments 和最大可用数量；不调用下单接口。
4. 单个 BTC/USDT 远离盘口的最小 Limit，确认 SUBMITTED 后 Cancel。
5. 单个 BTC/USDT 最小可成交 Limit，完整对账 fill/fee/balance。
6. ETH/USDT 重复步骤 4–5。
7. 人工批准后启用最小 Market canary。
8. 限定一个 account、一个 deployment、两个 instruments，连续 48 小时 soak。

每一级都需要 runbook 记录人工确认。没有自动 fallback；失败时解除 deployment binding 或关闭相应 flag。

## 18. 测试计划

### 18.1 单元/属性测试

- Decimal canonicalization、tick/step rounding、min/max/notional 边界。
- stable instrument/native/client id mapping。
- order/status/fill/fee/balance mapping。
- 乱序、重复、旧 generation、terminal resurrection 防护。
- error taxonomy、retry/circuit breaker、secret redaction。
- Hypothesis/参数化测试覆盖极小数、科学计数、尾随零和超精度输入。

### 18.2 契约测试

- Broker adapter manifest/capabilities/lifecycle certification。
- Broker V2 DTO JSON round-trip 与 Decimal 精度。
- V1/IBKR/Sim characterization 保持通过。
- OKX 专属 capability matrix 每个 required method 独立测试，不仅检查 `has`。
- Market Data V2 identity、clock、freshness、topic/cache contract。

### 18.3 集成与故障测试

- 使用脱敏 REST/WS fixtures，不依赖公网的 deterministic adapter test。
- OKX Demo 公共和私有 read-only probe。
- create/cancel/fill/reconcile 端到端 Paper。
- WS idle ping、连接限额、断线、漏事件、重复事件、队列溢出。
- REST `50011`/`50004`/5xx/timeout、clock skew、metadata drift、数据库/Redis 短暂不可用。
- Runner 重启后先 reconciliation 再 trading-ready。
- 在原 Runner 中切换 `sim`/既有 profile 与 `ccxt_crypto`，验证 profile、target 和 identifier 隔离且服务拓扑不变。

### 18.4 回归、性能与 soak

- 运行主仓库 Broker Runner、Orders、Account、Market Data、Risk、Strategy Spec 聚焦测试。
- 运行 Shared SDK 全量测试。
- adapter mapping 本地 p95 小于 10ms（不含交易所网络）；事件接收到发布 p95 小于 50ms。
- 两 symbol 完整 reconciliation 目标小于 30 秒；超时即不 ready。
- 4 小时无 task/connection/memory 单调泄漏；随后完成至少 48 小时 OKX Demo soak。
- soak 期间 unknown order、unexplained fill/position/balance drift 必须为零。

## 19. 监控与审计

关键指标：

- REST endpoint/user/instrument rate utilization、`50011`、order count。
- WS connection generation/count、reconnect、ping/pong、control-message count、queue depth/drop。
- clock skew、metadata hash/version/staleness。
- order ack/update/fill latency、UNKNOWN、duplicate/out-of-order。
- reconciliation duration/lag/diff count。
- balance/position drift、fee actual-vs-policy diff。
- market-data freshness、topic publish lag。
- secret redaction test failures。

审计事件至少包括：profile loaded、sandbox host verified、metadata accepted/changed、readiness transition、flag change、order command/result、cancel、reconciliation diff、secret rotation、binding attach/detach。审计 payload 不包含 signed query、API key、secret 或完整原生响应。

## 20. 部署与回滚

- 只升级现有 `broker-runner-service` 镜像；不得新增 Runner service/container/port/Watchdog target。
- 首次部署保持当前 active profile，不绑定 Crypto deployment，也不启用 private/trading。
- 通过现有 profile switch/readiness gate 激活 `ccxt_crypto`；容器操作继续使用原 `broker-runner` Watchdog action。
- 回滚顺序：关闭新开仓 → 撤销/确认 open orders → 完整 reconciliation → 解除 deployment binding → 关闭 private/public flag → 撤销 Demo key → 由 watchdog 停止 Runner。
- 不删除 schema、不回滚 Phase 0–3 nullable 字段；保留 order/fill/audit 记录。
- 如果存在 Demo position，不能直接停服务。先由人工决定用受控卖单归零或保留只读 Runner 管理，随后再次 reconciliation。
- 回滚时先完成 Crypto 对账和解除 binding，再通过原 Runner 的受控 profile switch 恢复先前 profile。

## 21. 已知风险与缓解

| 风险 | 缓解 |
| --- | --- |
| CCXT 快速发布产生 breaking behavior | 精确 pin、wheel hash、fixtures、升级独立审核 |
| Demo 与 Production 行为/流动性不同 | 仅声称 Paper 验证；不从 Demo 推断 Production readiness |
| Demo 资产被重置或人工调整 | generation/baseline 检测，无法归因时 blocked |
| WS 漏事件、空闲断线或连接限额 | ping/pong、受控重连、REST reconciliation、单调状态合并 |
| mutation timeout 导致重复订单 | client id 幂等查询，禁止盲重试 |
| filter/precision 变化 | metadata hash/version gate，Decimal revalidation |
| 余额被手工操作 | 专属账户、zero-base 起点、drift blocked |
| fee currency 不同 | 显式 feeCurrency 和新鲜 FX；缺失即 valuation blocked |
| secret 泄漏 | 专属 secret、结构化 redaction、日志扫描、权限最小化 |
| 地域/条款限制 | 部署前人工确认运行地区和 OKX Demo Trading 使用条件 |
| 多 profile 事件串线 | 单一 active profile、组合 target identity、切换前后 reconciliation，consumer 校验 target identity |

## 22. 人工审核选择项

审核人需明确确认：

1. 选择 OKX Demo Trading Spot 作为首个平台，不连接 OKX Production 或其他交易所。
2. 固定 `ccxt==4.5.56`，升级必须另审。
3. adapter 最终命名为 `ccxt_crypto`，代码位于 adapters 仓库独立 `packages/ccxt-crypto/`。
4. 首批仅 BTC/USDT、ETH/USDT；仅 Market、Limit GTC、Cancel。
5. Market order 使用 base quantity，并固定 `tgtCcy=base_ccy`。
6. execution/market-data target 使用第 6 节冻结值；复用原 `broker-runner-service` 和 Redis prefix。
7. 初始 fee policy 使用 maker 10 bps、taker 15 bps。
8. canary 账户允许保留 BTC/ETH 等既有资产；首次探测建立只读估值 baseline，资产持有不阻止 Adapter 切换。
9. 私有 WebSocket certification 失败时停在只读，不用 REST polling 降级完成门禁。
10. 首次 Demo mutation、Market canary 和每一级扩大都需要独立人工确认。
11. 48 小时 soak 是阶段完成门槛，不因自动测试通过而缩短。
12. 本设计批准不授权真实凭据、部署或 Paper 下单；这些动作按 runbook 单独确认。

## 23. 参考资料

设计时仅依据官方资料，访问日期均为 2026-08-09：

- [CCXT GitHub Releases — v4.5.56](https://github.com/ccxt/ccxt/releases/tag/v4.5.56)
- [CCXT Manual](https://github.com/ccxt/ccxt/wiki/Manual)
- [CCXT Pro Manual](https://github.com/ccxt/ccxt/wiki/ccxt.pro.manual)
- [OKX API Guide](https://www.okx.com/docs-v5/)
- [OKX API Best Practices](https://www.okx.com/docs-v5/trick_en/)
- [CCXT OKX adapter source](https://raw.githubusercontent.com/ccxt/ccxt/master/python/ccxt/okx.py)
- [CCXT Pro OKX adapter source](https://raw.githubusercontent.com/ccxt/ccxt/master/python/ccxt/pro/okx.py)
