# Phase 4：Crypto Spot Paper Adapter 部署与运行 Runbook

## 1. 状态与授权边界

| 项目 | 内容 |
| --- | --- |
| 状态 | `UNDER_REVIEW` |
| 适用环境 | OKX Demo Trading Spot only |
| 适用资产 | BTC/USDT、ETH/USDT Spot |
| 设计文档 | `docs/V2/phases/phase-4-design.md` |
| 当前授权 | 仅审核 runbook；未授权实现、凭据、部署或订单 mutation |

本 runbook 中带有“人工门禁”的动作，必须在执行记录中填写操作者、UTC 时间、证据位置和结论。不得因为测试通过而自动执行下一阶段。

## 2. 固定身份与拓扑

```text
adapterId             = ccxt_crypto
executionTargetId     = okx-spot-demo-paper-1
marketDataTargetId    = okx-spot-demo-market-1
riskDomainId          = crypto_spot_24x7
serviceRegistryName   = broker-runner-crypto-paper
redisChannelPrefix    = broker_runner.crypto.paper.1
localPort             = 8125
containerName         = algo-trader-broker-runner-crypto-paper
watchdogService       = broker-runner-crypto-paper
```

Crypto Runner 必须和 `broker-runner-service` 使用不同端口、service name、container、PID/log、Redis prefix、active adapter key 和 secret。

## 3. 前置条件

开始任何实现或运行前确认：

- `phase-4-review.md` 已记录 `decision: APPROVED`、审核人、UTC 时间和批准设计 commit。
- 开发分支已 rebase 到人工指定的 Phase 0–3 最终集成 commit，主仓库和 Shared SDK 工作区状态已记录。
- Python 3.11；固定 `ccxt==4.5.56`，wheel hash/SBOM 已记录。
- Broker SDK、Shared SDK、Orders、Account、Market Data、Risk、Strategy Spec 使用审核的兼容版本。
- `BTC/USDT`、`ETH/USDT` InstrumentRef/binding/metadata fixture 已批准。
- 专属 OKX Demo Trading account 已建立并固定 Spot mode；BTC/ETH 初始 total 为零，没有 OKB 或其他未批准资产，所有 liabilities 为零。
- 专属 Demo API key/secret/passphrase 已确认读取和 Spot trade 权限；withdraw/transfer/margin/borrow 不可用。
- 运行地区、网络出口和 OKX Demo Trading 使用条件已经人工确认。
- service-watchdog 已配置 `broker-runner-crypto-paper` action；业务服务没有 Docker socket/API 权限。
- Legacy IBKR/Sim characterization 和 Phase 0–3 回归通过。

## 4. 配置清单

### 4.1 非 secret 配置

实现后以 `config/broker_runner_crypto_paper.env.example` 为模板生成本地私有文件 `config/broker_runner_crypto_paper.env`。示例文件只能包含空 secret：

```text
BROKER_RUNNER_APP_NAME=Crypto Paper Broker Runner
BROKER_RUNNER_HOST=127.0.0.1
BROKER_RUNNER_PORT=8125
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS=ccxt_crypto
BROKER_RUNNER_DEFAULT_ADAPTER_ID=ccxt_crypto
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY=broker_runner:crypto:paper:1:active_adapter_id
BROKER_RUNNER_EVENT_CHANNEL_PREFIX=broker_runner.crypto.paper.1
BROKER_RUNNER_SERVICE_REGISTRY_NAME=broker-runner-crypto-paper
BROKER_RUNNER_SERVICE_REGISTRY_PORT=8125
BROKER_RUNNER_CCXT_CRYPTO_EXCHANGE_ID=okx
BROKER_RUNNER_CCXT_CRYPTO_SANDBOX=true
BROKER_RUNNER_CCXT_CRYPTO_LIVE=false
BROKER_RUNNER_CCXT_CRYPTO_ALLOWED_SYMBOLS=BTC/USDT,ETH/USDT
BROKER_RUNNER_CCXT_CRYPTO_EXECUTION_TARGET_ID=okx-spot-demo-paper-1
BROKER_RUNNER_CCXT_CRYPTO_MARKET_DATA_TARGET_ID=okx-spot-demo-market-1
BROKER_RUNNER_CCXT_CRYPTO_REST_MAX_CONCURRENCY=4
BROKER_RUNNER_CCXT_CRYPTO_RECONCILE_INTERVAL_SECONDS=60
BROKER_RUNNER_CCXT_CRYPTO_FULL_RECONCILE_INTERVAL_SECONDS=900
BROKER_RUNNER_CCXT_CRYPTO_CLOCK_SKEW_BLOCK_MS=1000
BROKER_RUNNER_CCXT_CRYPTO_PUBLIC_DATA_ENABLED=false
BROKER_RUNNER_CCXT_CRYPTO_PRIVATE_READ_ENABLED=false
BROKER_RUNNER_CCXT_CRYPTO_TRADING_ENABLED=false
BROKER_RUNNER_CCXT_CRYPTO_MARKET_ORDER_ENABLED=false
```

### 4.2 Secret

只在 Runner 专属 secret store/env 注入：

```text
BROKER_RUNNER_CCXT_CRYPTO_API_KEY
BROKER_RUNNER_CCXT_CRYPTO_SECRET
BROKER_RUNNER_CCXT_CRYPTO_PASSPHRASE
```

不得：

- 写入 git tracked `.env`、数据库配置、Redis、Workflow 或 deployment payload。
- 在命令行参数、shell history、日志、exception detail、health/profile API 中显示。
- 与 OKX Production、IBKR、Alpaca 或其他 Runner 共用。
- 把 signed request/query 或 CCXT verbose raw payload写入日志。

Secret rotation 后记录不可逆 fingerprint 变化，重启 Runner 并完成 full reconciliation；不得直接恢复 trading-ready。

## 5. Schema 与数据验证

Phase 4 设计不新增破坏性 schema migration。依赖 Phase 2 的 broker-neutral nullable 字段和组合身份。部署代码前在目标数据库执行只读验证：

```sql
SHOW COLUMNS FROM orders LIKE 'instrument_id';
SHOW COLUMNS FROM orders LIKE 'asset_class';
SHOW COLUMNS FROM orders LIKE 'execution_target_id';
SHOW COLUMNS FROM orders LIKE 'broker_order_id';
SHOW COLUMNS FROM orders LIKE 'quantity_decimal';
SHOW COLUMNS FROM orders LIKE 'price_decimal';

SELECT execution_target_id, broker_order_id, COUNT(*) AS duplicate_count
FROM orders
WHERE execution_target_id IS NOT NULL
  AND broker_order_id IS NOT NULL
GROUP BY execution_target_id, broker_order_id
HAVING COUNT(*) > 1;
```

期望：全部字段存在，duplicate query 返回零行。若 Phase 0–3 最终实现使用等价字段名，执行前把 SQL 更新为实际 schema，并由审核人确认映射。

部署后验证 Crypto canary 记录：

```sql
SELECT id, instrument_id, asset_class, execution_target_id,
       broker_order_id, quantity_decimal, price_decimal, status
FROM orders
WHERE execution_target_id = 'okx-spot-demo-paper-1'
ORDER BY id DESC
LIMIT 20;
```

回滚不删除这些记录，不执行 down migration。

## 6. 构建与离线验证

以下命令在实现完成后运行；当前设计审核阶段不执行：

```bash
python -m pip show ccxt
python -c 'import ccxt; assert ccxt.__version__ == "4.5.56"'
python -c 'import ccxt.pro as ccxtpro; assert hasattr(ccxtpro, "okx")'

pytest -q tests/broker_runner/test_ccxt_crypto_profile.py
pytest -q tests/broker_runner/test_ccxt_crypto_adapter.py
pytest -q tests/broker_runner/test_ccxt_crypto_quantizer.py
pytest -q tests/broker_runner/test_ccxt_crypto_reconciliation.py
pytest -q tests/broker_runner/test_ccxt_crypto_secret_redaction.py
pytest -q tests/broker_runner tests/orders tests/account tests/market_data
pytest -q tests/common/test_unified_runtime_contract.py
```

Shared SDK 仓库还需运行：

```bash
cd ../ati-shared-sdk
pytest -q
```

构建镜像并生成 SBOM 后验证：

- 镜像内只存在审核的 CCXT 版本。
- 无 OKX Production URL override 或 secret 被烘焙进镜像。
- `ccxt_crypto` 未显式 enable 时不会成为 active adapter。
- IBKR/Sim Runner 镜像和默认 profile 行为不变。

## 7. 本地启动、停止和健康检查

实现阶段为 `scripts/run/backend.sh` 增加独立逻辑服务 `broker_runner_crypto`。预期命令：

```bash
./scripts/run/backend.sh start broker_runner_crypto
./scripts/run/backend.sh status broker_runner_crypto
curl -fsS http://127.0.0.1:8125/healthz
curl -fsS http://127.0.0.1:8125/broker/manifest
curl -fsS http://127.0.0.1:8125/broker/capabilities
curl -fsS http://127.0.0.1:8125/broker/connection
./scripts/run/backend.sh stop broker_runner_crypto
```

预期日志：

```text
logs/broker_runner_crypto/broker_runner_crypto.log
```

健康状态分层：

| 状态 | 含义 | 可执行动作 |
| --- | --- | --- |
| `process_healthy` | 进程和本地依赖可用 | 无交易 |
| `public_ready` | sandbox host、metadata、公共流正常 | 公共行情 |
| `private_read_ready` | 账户认证和私有流正常 | 只读账户 |
| `reconciled` | REST/WS/OMS 无未解释差异 | 仍取决于 flag |
| `trading_ready` | 人工 flag + 所有门禁通过 | 仅 allowlist Paper |
| `blocked` | 任一关键门禁失败 | 只允许诊断/撤单/人工处置 |

`/healthz` 进程健康不等于 trading-ready；部署 binding 只能依据 readiness/capability snapshot。

## 8. 容器部署与 service-watchdog

容器服务固定：

```text
service: broker-runner-crypto-paper
container: algo-trader-broker-runner-crypto-paper
health: http://broker-runner-crypto-paper:8125/healthz
watchdog action: /watchdog/actions/services/broker-runner-crypto-paper/{start|stop|restart}
```

只能通过 service-watchdog 执行容器操作。例如，经人工批准后：

```bash
curl -fsS -X POST \
  http://service-watchdog:8110/watchdog/actions/services/broker-runner-crypto-paper/restart
```

禁止 backend、Orders、Market Data、adapter 或运维脚本直接调用 Docker API/CLI。Crypto Runner restart action 不得匹配或重启 `broker-runner-service`。

首次部署：

1. 部署独立 Runner，所有 Crypto flags 为 false，无 deployment binding。
2. 验证 process health、manifest、profile identity、service registration 和 Redis prefix。
3. 确认 IBKR Runner health、service registration、event lag 不受影响。
4. 进入公共行情门禁。

## 9. 接口、Redis 和日志验证

### 9.1 接口

验证：

- `/healthz`：进程状态与 readiness 分离。
- `/broker/manifest`：`adapter_id=ccxt_crypto`、environment=`PAPER`、Live capability=false。
- `/broker/capabilities`：只声明已 certification 的 Spot 能力。
- `/broker/connection`：显示 sandbox、generation、public/private/reconciliation 状态，不显示 URL query/secret。
- Phase 2 V2 order/balance/position/execution 接口：必须校验 target identity。

### 9.2 Redis channel/key

预期专属 channel：

```text
broker_runner.crypto.paper.1.v2.order_updates
broker_runner.crypto.paper.1.v2.fills
broker_runner.crypto.paper.1.v2.balances
broker_runner.crypto.paper.1.v2.positions
broker_runner.crypto.paper.1.connection_state
broker_runner.crypto.paper.1.reconciliation
```

公共行情：

```text
market.v2.ticker.crypto-spot:BTC-USDT:OKX
market.v2.ticker.crypto-spot:ETH-USDT:OKX
market.v2.trade.crypto-spot:BTC-USDT:OKX
market.v2.trade.crypto-spot:ETH-USDT:OKX
market.v2.bar.<instrumentId>.<timeframe>
```

内部 reconciliation key 必须含 target：

```text
broker:reconciliation:okx-spot-demo-paper-1:cursor
broker:reconciliation:okx-spot-demo-paper-1:generation
```

验证任何 Crypto private event 都没有进入 Legacy `broker_runner.*` channel；任何 IBKR event 也没有进入 Crypto prefix。

### 9.3 日志

重点事件：

```text
broker.crypto.sandbox_host_verified
broker.crypto.metadata_accepted
broker.crypto.public_stream_ready
broker.crypto.private_stream_ready
broker.crypto.reconciliation_completed
broker.crypto.readiness_changed
broker.crypto.order_unknown
broker.crypto.balance_drift
broker.crypto.rate_limited
```

日志扫描必须证明不存在 API key、secret、passphrase、signature、signed query、认证 header 或完整 account id。

## 10. Canary 执行步骤

### Gate A：公共行情只读

配置：

```text
PUBLIC_DATA_ENABLED=true
PRIVATE_READ_ENABLED=false
TRADING_ENABLED=false
MARKET_ORDER_ENABLED=false
```

至少观察 24 小时：

- BTC/ETH ticker、trade、bar freshness 满足契约。
- metadata hash 稳定，无未知交易语义字段。
- WS reconnect/轮换可恢复，无持续 drop。
- 无 private REST/WS 和 order mutation。

人工门禁 A：记录证据并批准进入 private read。

### Gate B：私有账户只读

配置：

```text
PRIVATE_READ_ENABLED=true
TRADING_ENABLED=false
```

至少观察 24 小时：

- BTC/ETH 初始 total=0；USDT baseline 已确认。
- open orders、my trades、balance 和 WS stream 可完整 reconciliation。
- 断线/重启后先 reconciled 再 private_read_ready。
- provider mutation count=0。

人工门禁 B：确认 key 权限、secret redaction、余额 baseline，批准离线订单映射与鉴权只读 probe。

### Gate C：无撮合 mutation probe

离线验证 BTC/ETH 两个 symbol 的 quantity/tick/notional 边界以及 `tdMode=cash`、`tgtCcy=base_ccy`、`clOrdId` 映射。在线仅调用鉴权只读 API，验证签名、Spot mode、余额/liabilities、account instruments、trade fee 与最大可用数量；不得调用 place/amend/cancel order endpoint。

人工门禁 C：批准首个可撤 Limit canary，记录 account/deployment/instrument/最大 notional。

### Gate D：Limit submit/cancel

1. 仅绑定一个 canary deployment、BTC/USDT、固定最大 notional。
2. `TRADING_ENABLED=true`，`MARKET_ORDER_ENABLED=false`。
3. 提交远离盘口、满足 min-notional 的最小 GTC Limit。
4. 确认 OMS/REST/WS 都为 SUBMITTED。
5. Cancel，确认 terminal CANCELLED、无 fill、余额锁定解除。
6. full reconciliation diff=0。

人工门禁 D：批准最小可成交 Limit。

### Gate E：Limit fill 与 ETH 扩展

- BTC/USDT 最小可成交 Limit，确认 fill、fee、position、balance、cost basis。
- 人工处置回到 BTC 零余额并再次对账。
- ETH/USDT 重复 submit/cancel/fill/归零。

人工门禁 E：批准最小 Market canary。

### Gate F：Market 与 7 天 soak

配置：

```text
MARKET_ORDER_ENABLED=true
```

- 单个最小 BTC Market，随后受控卖出归零。
- 单个最小 ETH Market，随后受控卖出归零。
- 固定一个 account、一个 deployment、两个 instruments 连续至少 7 天 Paper soak。
- 不扩大 notional、symbol 或 account。

Phase 4 完成要求 unknown order、unexplained fill/position/balance drift、secret leak 均为零。

## 11. 扩大和停止条件

允许进入下一 gate 的必要条件：

- 本 gate 规定观察时间完成。
- readiness 稳定、reconciliation diff=0。
- rate limit/WS/clock/metadata 无未解释告警。
- 审核人明确批准并记录 UTC 时间。

立即停止扩大并关闭新开仓：

- `sandboxMode`/`x-simulated-trading: 1` 缺失、WebSocket host 不是 `wspap.okx.com`，或 Production flag/URL 出现。
- key permission 不符合，或怀疑 secret 泄漏。
- metadata/precision/limit 不兼容变化。
- clock skew 超过 1 秒。
- `50011` 持续、WS connection/control-message 限额逼近、WS queue drop、私有流无法恢复。
- UNKNOWN order 未在规定窗口内解释。
- 任一 unexplained order/fill/balance/position。
- 跨 Runner channel/identifier 污染。
- database/Redis 不可用导致幂等或 reconciliation 无法证明。

## 12. 关键指标与建议告警

| 指标 | Warning | Block/停止 |
| --- | --- | --- |
| clock skew | >250ms | >1000ms |
| quote freshness | >5s | >10s |
| trade freshness | >15s | >30s |
| reconciliation lag | >60s | >180s 或 diff 非零 |
| full reconciliation duration | >20s | >30s |
| WS queue usage | >50% | drop 或 >90% |
| OKX `50011` | 任一次告警并 backoff | 持续三次/窗口 |
| WS 新建连接 | 接近 3 次/秒/IP | 达到或超过官方限额 |
| WS 控制消息 | 接近 480 次/小时/连接 | 达到或超过官方限额 |
| UNKNOWN order | 任一次 | 未按 SLA 解释 |
| balance/position drift | 任意非零 | 立即 blocked |
| metadata hash change | 任意 | 交易语义字段变化立即 blocked |

告警阈值可在设计审核中调整，但 Block 条件不得由 adapter 自动降低。

## 13. 故障诊断

### 13.1 Sandbox host 错误

- 关闭 `TRADING_ENABLED` 和 private read。
- 检查解析后的 CCXT URLs 只显示 host，不输出 query/secret；REST host 只能是 allowlist 中的 `www.okx.com`/`openapi.okx.com`，Demo WebSocket 必须为 `wspap.okx.com`，不得为 `ws.okx.com`。
- 确认 `set_sandbox_mode(True)` 是 exchange 创建后的第一个调用，并确认所有 Demo REST 请求带 `x-simulated-trading: 1`；REST host 本身不能证明处于 Demo。
- 不允许手工覆盖到 Production host 或移除 simulated header 继续测试。

### 13.2 Order status UNKNOWN

- 禁止重提订单。
- 按 native client order id、broker order id、symbol 查询。
- 检查 private order/fill stream 和 recent my trades。
- 运行 full reconciliation；保留 request correlation id 和脱敏 response hash。
- 无法解释则关闭新开仓并交人工决策。

### 13.3 WS 断线或 queue overflow

- 标记 generation stale，暂停新 mutation。
- bounded backoff 重连，不并发创建多连接。
- 重连后执行 full reconciliation，再恢复 readiness。
- 发生 drop 时本 gate 证据失效，观察窗口重新计时。

### 13.4 Metadata/precision/limit drift

- 保存新旧 normalized diff 和 hash。
- 禁止 BTC/ETH 新订单；已有 open orders 由人工决定 cancel。
- 更新 fixture、InstrumentRef metadataVersion 和 binding 后重新审核。

### 13.5 Balance drift

- 关闭新开仓，快照 free/used/total、open orders、fills。
- 区分订单锁定、fee、Demo 资产重置/调整、外部手工操作。
- 不能解释时不自动修正 OMS position，不恢复 trading-ready。

### 13.6 Rate limit

- 收到 `50011` 后停止非必要 reconciliation，按 endpoint/user/instrument 维度进行 bounded backoff。
- 检查下单 60 次/2 秒、余额 10 次/2 秒、账户 instruments 20 次/2 秒与 sub-account 订单总量 1000 次/2 秒预算；WS 同时检查连接及控制消息预算。
- 不轮换 key/IP 规避交易所限制。

## 14. 回滚

### 14.1 有序回滚

1. `TRADING_ENABLED=false`、`MARKET_ORDER_ENABLED=false`。
2. 获取并核对 open orders；由人工批准后逐一 cancel。
3. full reconciliation，确认 order/fill/balance/position 状态。
4. 如有 BTC/ETH position，由人工选择受控卖出归零或保持只读 Runner；禁止直接遗留无人管理 position。
5. 解除 canary deployment 的 execution/market-data/risk binding。
6. `PRIVATE_READ_ENABLED=false`，必要时保留公共行情诊断。
7. 撤销 Demo API key。
8. 通过 service-watchdog 停止 `broker-runner-crypto-paper`。
9. 验证 IBKR/Sim Runner health 和 channels 未变化。

### 14.2 回滚后数据

- 保留 Phase 2/4 新增 nullable schema、订单、成交、audit 和 reconciliation 证据。
- 不删除 Redis 证据 key，先设置审核批准的保留期；secret 从不在 Redis 中。
- terminal order/fill 不重写为 Legacy identity。
- 再次启用必须使用新的运行记录，重新从 Gate A/B 或审核指定 gate 开始。

## 15. 执行记录模板

```text
gate:
operator:
reviewer:
startedAtUtc:
completedAtUtc:
algoTraderCommit:
sharedSdkCommit:
ccxtVersion:
ccxtWheelSha256:
containerImageDigest:
executionTargetId:
accountFingerprint:
instruments:
maxNotionalUsdt:
evidencePath:
reconciliationDiffCount:
unknownOrderCount:
balanceDriftCount:
secretScanResult:
decision: APPROVED_TO_EXPAND | HOLD | ROLLBACK
notes:
```

## 16. 人工联系人/决策点

在 `phase-4-review.md` 或部署记录中填写，不在仓库中写个人 secret/contact token：

- 设计审核人：待填写。
- OKX Demo key/权限负责人：待填写。
- 首次 private read 批准人：待填写。
- 首次 Limit mutation 批准人：待填写。
- 首次 Market mutation 批准人：待填写。
- soak 验收人：待填写。
- 异常 position/balance 的最终处置人：待填写。
