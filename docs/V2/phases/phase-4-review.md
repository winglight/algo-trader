# Phase 4：Crypto Spot Paper Adapter 审核记录

## 1. 当前状态

```yaml
phase: 4
status: APPROVED_FOR_DEVELOPMENT
decision: APPROVED
reviewer: workspace-user
reviewedAtUtc: 2026-08-09T10:09:55Z
approvedDesignCommit: 8f05c2e1dd41e163c35eac7255e2b85a3f8a8ddf
approvedRunbookCommit: 8f05c2e1dd41e163c35eac7255e2b85a3f8a8ddf
constraints:
  - OKX Production and every non-OKX exchange remain disabled.
  - Credentials, exchange connectivity, deployment, and order mutations require separate runbook approvals.
  - All public/private/trading/market-order feature flags remain false by default.
exceptions: []
```

在 `decision` 变为 `APPROVED` 且 reviewer、UTC 时间、批准 commit/hash、限制条件/例外完整之前：

- 不得把 Phase 4 状态改为 `IN_PROGRESS`。
- 不得实现或安装 CCXT adapter。
- 不得接收、查看或配置任何 OKX Production/Demo API key、secret 或 passphrase。
- 不得启用公共/私有 exchange 连接。
- 不得部署或切换到 `ccxt_crypto` profile。
- 不得提交 Demo/Paper 或 Production 订单。

## 2. 提交审核的材料

- [Phase 4 设计方案](phase-4-design.md)
- [Phase 4 部署与运行 Runbook](phase-4-runbook.md)
- 总体方案：`docs/V2/multi_asset_trading_infrastructure_final_plan.md`

设计基线：

```text
algo-trader: 445a0e030e1c920c44970e853aa9e5c3c6bcc494
ati-shared-sdk: 9c205f9
design branch: codex/phase-4-crypto-spot-paper-design
```

开始开发前必须把实际 Phase 0–3 最终集成 commit 填入下方，并确认本设计已 rebase：

```yaml
phase0To3IntegrationCommit: 445a0e030e1c920c44970e853aa9e5c3c6bcc494
phase0To3SharedSdkCommit: d2e96aba5d359b518b561b8f5a868b42bd119eaf
rebaseConfirmedBy: codex
rebaseConfirmedAtUtc: 2026-08-09T10:09:55Z
```

## 3. 需要审核人明确确认的结论

请逐项填写 `APPROVED`、`REJECTED` 或限制条件：

| # | 审核项 | 结论/限制 |
| --- | --- | --- |
| 1 | 首个平台选择 OKX Demo Trading Spot，不连接 OKX Production 或其他交易所 | APPROVED |
| 2 | 固定 `ccxt==4.5.56`，升级另审 | APPROVED |
| 3 | adapter 名称/path 为 `ccxt_crypto` / 独立 adapter package | APPROVED |
| 4 | 首批仅 BTC/USDT、ETH/USDT Spot | APPROVED |
| 5 | 仅 Market、Limit GTC、Cancel；禁用 margin/withdraw/transfer | APPROVED |
| 6 | Market quantity 固定为 base quantity，并固定 `tgtCcy=base_ccy` | APPROVED |
| 7 | 复用原 `broker-runner-service`；使用独立 target/account/secret/rate-limit 边界 | APPROVED（按用户复审修订） |
| 8 | maker/taker 初始 cost policy 分别为 10/15 bps | APPROVED |
| 9 | canary 账户允许保留既有资产；切换不得要求清仓，非零 liability 和未解释 drift 仍 fail closed | APPROVED（按用户复审修订） |
| 10 | private WS certification 失败时停在只读，不以 REST polling 降级 | APPROVED |
| 11 | 首次 private/Limit/Market 和每次扩大单独人工确认 | APPROVED |
| 12 | 48 小时 Paper soak 为完成门槛 | APPROVED（按用户复审修订） |
| 13 | 本次设计批准不自动授权凭据、部署或任何订单 mutation | APPROVED |

## 4. 审核意见

```text
reviewerComments: 用户明确要求三个仓库开始按设计文档实现，视为开发授权。

requiredChanges:

approvedExceptions:

securityConstraints: Demo 凭据仅从 Broker Runner 专属 env 读取；允许公共与私有只读验证，不提交 Demo/Production 订单。

canaryConstraints: 每一级 canary 继续按 runbook 单独人工批准。

```

## 5. 决策填写模板

批准时将第 1 节 YAML 更新为类似：

```yaml
phase: 4
status: APPROVED_FOR_DEVELOPMENT
decision: APPROVED
reviewer: <name-or-id>
reviewedAtUtc: <YYYY-MM-DDTHH:MM:SSZ>
approvedDesignCommit: <git-commit>
approvedRunbookCommit: <git-commit>
constraints:
  - Production capability must remain disabled.
  - OKX Demo credentials, deployment, and mutations require separate runbook approvals.
exceptions: []
```

如果需要修改设计，保持 `UNDER_REVIEW/PENDING`，先修订 design/runbook 并生成新的审核 commit；不得批准旧 hash 后继续修改关键语义。

## 6. 开发后验收占位

以下内容不在设计批准时填写：

```yaml
implementationCommit: c449a113df90b3b44a9bad47a3cbd94d13abd45c
sharedSdkImplementationCommit: d2e96aba5d359b518b561b8f5a868b42bd119eaf
adapterImplementationCommit: acb221f1b6dbd843c765ea9a88e2f73fdd221b63
frontendImplementationCommit: 462f268ad8df2bacfaabcbca82f504dbebc2b202
ccxtWheelSha256: "1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d"
imageDigest: "sha256:d1197924f17879490d4442759be74f076fb6b986e37e5c25da9b21eddcea936d"
imageDigestStatus: "STALE_AFTER_ACCOUNT_VALUATION_CHANGE：需按当前 commits 重新构建后替换"
offlineTests: "Phase 4 + Orders 组合套件 254 passed；CCXT Adapter 36 passed；Shared SDK 320 passed；前端 typecheck/lint/功能测试/生产构建通过；完整 Broker Runner 保留 1 个非 Phase 4 ProjectX 既有失败"
publicReadOnlyGate: "HOLD：OKX Demo metadata/ticker/bar/trade 即时验证通过；尚未完成连续 4 小时观察"
privateReadOnlyGate: "HOLD：private probe/reconciliation 通过，0 open orders/0 executions，允许保留 BTC/ETH；尚未完成连续 4 小时观察"
limitCanaryGate: null
marketCanaryGate: null
fortyEightHourSoak: null
secretScan: "PASS：Broker Runner 日志中 API key/secret/passphrase 字面值及认证 header/signature/signed-query 匹配均为 0"
reconciliationResult: "PASS：executionTargetId=okx-spot-demo-paper-1，0 order updates/0 fills；9 个 broker-neutral 字段、组合唯一索引、target-scoped Redis cursor/generation 和 broker.crypto.* 审计事件均已在线验证"
finalDecision: PENDING
```

### 6.1 2026-08-10 开发后验证记录

- 四个仓库已在本地合并到同名 `main`；未推送远端。
- 运行拓扑保持单一 `algo-trader-broker-runner`，未创建专用 Crypto Runner。
- 当前 active profile 为 `ccxt_crypto`，environment=`PAPER`，sandbox/Demo REST 与 WebSocket 证据通过。
- Gate A 当前为 `PUBLIC_DATA_ENABLED=true`、`PRIVATE_READ_ENABLED=false`；`TRADING_ENABLED=false`、`MARKET_ORDER_ENABLED=false`。
- 公共流协议已修复为 Runner 既有 awaitable stream contract；BTC/ETH ticker、BTC bar、ETH trade 在线只读 probe 均通过。
- Broker Redis channel 和临时 market stream envelope 均携带 `adapterId`、`executionTargetId`、`marketDataTargetId`；短时复测 6/6 broker 事件、38/38 ticker 事件身份完整。
- OKX `50102` 启动故障已通过 CCXT `adjustForTimeDifference` 修复，重启后 readiness 恢复。
- MariaDB `orders` 已新增 `instrument_id`、`asset_class`、`venue`、`execution_target_id`、`broker_order_id`、`broker_permanent_id`、`broker_native_status`、`quantity_decimal`、`price_decimal`；字段均 nullable，Legacy 字段兼容双写，组合唯一索引重复计数为 0。
- Redis 已生成 `broker:reconciliation:okx-spot-demo-paper-1:{cursor,generation}`；cursor 仅保存 target、generation、时间、各集合计数和 snapshot hash，不保存账户明细。
- 默认 `LOG_LEVEL=WARNING` 下已在线观察 sandbox、metadata、reconciliation、readiness、private/public stream 结构化事件；rate-limit、unknown order、balance drift 异常事件通过单测验证，在线未发生。
- Gate A/B 最短观察时间经用户复审调整为各 4 小时；最终 Paper soak 经用户复审调整为 48 小时。
- `docker-broker-runner-service:latest` 曾于 2026-08-10 构建为 `sha256:d1197924f17879490d4442759be74f076fb6b986e37e5c25da9b21eddcea936d`（linux/arm64），镜像内验证 `ccxt==4.5.56`、`algo-trader-broker-adapter-ccxt-crypto==0.1.0`。此 digest 早于账户聚合估值修复，当前标记为 stale；构建 wheelhouse 中 `ccxt-4.5.56-py2.py3-none-any.whl` 的 SHA-256 仍为 `1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d`。

### 6.2 Gate A 正式观察（进行中）

```yaml
decision: IN_PROGRESS
restAndMetadataRunId: gate-a-20260810T041530Z
restAndMetadataStartedAtUtc: 2026-08-10T04:17:45.153505Z
publicStreamRunId: gate-a-stream-20260810T052220Z
publicStreamStartedAtUtc: 2026-08-10T05:23:25.601111Z
effectiveFourHourDeadlineUtc: 2026-08-10T09:23:25.601111Z
runtimeImageDigest: sha256:d1197924f17879490d4442759be74f076fb6b986e37e5c25da9b21eddcea936d
publicDataEnabled: true
privateReadEnabled: false
tradingEnabled: false
marketOrderEnabled: false
```

- REST/metadata 记录器持续验证 health、PAPER/sandbox identity、两个 metadata hash、BTC/ETH ticker 与 1m bar freshness。
- Redis 公共流记录器持续验证 BTC/ETH ticker/trade/bar 六条 channel 的 adapter/target identity、sequence 单调性、payload freshness 和最大连续间隔。
- 已观察到 OKX Demo public WS ping/pong timeout；Runner 以 1 秒初始 backoff 重建 iterator。该现象不提前判 PASS，最终以完整四小时流记录器是否出现超过 ticker/trade 120 秒、bar 180 秒的持续 gap 为准。
- 任何一个记录器 FAIL、容器重启、flags 漂移、metadata hash 变化或流 identity/sequence 异常，Gate A 均保持 HOLD 并重新开始观察窗口。

仍为 HOLD 的项目：

1. Gate A 的 REST/metadata 与六条公共流四小时观察正在执行；Gate B、Gate D/E/F mutation canary 和 48 小时 soak 尚未完成。任何订单 mutation 仍需人工单独批准。
2. 全量核心套件仍有两个非 Phase 4 失败：ProjectX MLL reason code 期望不一致，以及 latest-price bar source 期望 `bar_close_1s`、实际 `bar_close_5s`。
