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
  - Phase 4 public/private/trading/market-order test flags were removed on 2026-08-11;
    deployed capability is determined by the configured OKX Demo profile and real readiness.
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
implementationCommit: 1c370f4afeea48facb167bd921ae4becf6d49d4e
sharedSdkImplementationCommit: 2c08165f444ee9048b66fc64f90f537025cfdaf2
adapterImplementationCommit: c9a7893193c195753cfaa8f1ab7dcea8ab5dbc19
frontendImplementationCommit: 462f268ad8df2bacfaabcbca82f504dbebc2b202
ccxtWheelSha256: "1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d"
ccxtAdapterWheelSha256: "31ec9c5614b885cf5fd45db7e9884bab531dc1133d0f677ff18cd0c7761c9dbc"
brokerSdkWheelSha256: "f9d111923f6ddc16417125f3fbe40afb380ce75a9a78ff4bc0362d17c0bc3e13"
imageDigest: "sha256:cd40ad7346b30d709447924768bef656f6f5a99dc57fef68a67a57666f6985fb"
imageDigestStatus: "CURRENT_AFTER_REST_WS_ISOLATION"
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
- 修复后的 `docker-broker-runner-service:latest` 已于 2026-08-10 构建为 `sha256:8c72e1154f002384e781630140e706a581bd15ce5096f538322e403cc608c08f`（linux/arm64），镜像内验证 Adapter `0.1.0`、`ccxt==4.5.56`、`aiohttp==3.14.3`。同次缓存命中的 wheel-builder 工件 SHA-256：CCXT `1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d`、CCXT Adapter `5bbbe06339c85eed46ffa55b3323c3a9c0a1182243efaa195e0f90e6e65fcfac`、Broker SDK `78979621f1dd1e896cf62abbb3beeafccae46eb23e95c2b192c88afa759b77e5`。

### 6.2 Gate A 首次正式观察（失败，证据保留）

```yaml
decision: FAIL
restAndMetadataRunId: gate-a-20260810T041530Z
restAndMetadataStartedAtUtc: 2026-08-10T04:17:45.153505Z
restAndMetadataLastSampleAtUtc: 2026-08-10T07:11:55.510373Z
restAndMetadataResult: INCOMPLETE_NO_SUMMARY
publicStreamRunId: gate-a-stream-20260810T052220Z
publicStreamStartedAtUtc: 2026-08-10T05:23:25.601111Z
publicStreamFailedAtUtc: 2026-08-10T05:52:20.413045Z
publicStreamDurationSeconds: 1734.805
failure: stale trade payload for BTC/USDT:trade
runtimeImageDigest: sha256:d1197924f17879490d4442759be74f076fb6b986e37e5c25da9b21eddcea936d
publicDataEnabled: true
privateReadEnabled: false
tradingEnabled: false
marketOrderEnabled: false
```

- REST/metadata 记录器累计写入 176 条事件，最后一次成功样本为 `2026-08-10T07:11:55.510373Z`；配套六流记录器已失败且本记录器停止时没有 `summary.json`，不能作为 PASS 证据。
- 六条公共流记录器在 1,734.805 秒时检测到 BTC/USDT trade payload 超过 120 秒 freshness 上限，按 fail-closed 规则写入 `decision=FAIL`。失败前其余五条流的 identity、sequence 和 gap 检查没有触发失败。
- 根因是 CCXT Pro `watch_trades` 返回的缓存批次被 Adapter 重复发布；Adapter 提交 `eaf4db6` 已增加 bounded 去重并丢弃超过 freshness 上限的缓存成交。真实无新成交时不会伪造事件，记录器仍会按持续 gap fail closed。
- 主程序提交 `07e4ce02` 已将 CCXT 完整传递依赖锁定在 Adapter wheelhouse，启用 Builder 缓存和有界下载重试；新最终镜像尚待构建并记录 digest。
- 修复镜像部署后必须创建新的 REST/metadata 与六流 run id，从共同有效起点重新连续观察四小时；本次失败窗口不得拼接或续跑。

### 6.3 Gate C–F 分阶段人工批准

```yaml
decision: APPROVED_TO_EXECUTE_GATES_C_THROUGH_F_CONDITIONALLY
approvedBy: workspace-user
approvedAtUtc: 2026-08-10T12:54:44.938699Z
approvalSource: explicit-user-instruction
executionTargetId: okx-spot-demo-paper-1
environment: OKX_DEMO_PAPER_ONLY
instruments:
  - crypto-spot:BTC-USDT:OKX
  - crypto-spot:ETH-USDT:OKX
maxNotionalUsdtPerCanary: 10
constraints:
  - Gate A 和 Gate B 的两份四小时 summary 及各自零 mutation 日志审计必须先 PASS。
  - 严格按 Gate C、D、E、F 顺序执行；任一 gate 未通过时不得扩大。
  - 每次只允许一个 canary order，使用交易所允许的最小有效 quantity/notional，且名义价值不得超过 10 USDT。
  - Gate D 仅执行远离盘口的 GTC Limit submit/cancel；Gate E/F 仅执行规定的最小成交与受控归零。
  - 仅允许 Spot cash；margin、borrow、transfer、withdraw 和所有 Production endpoint 永久禁止。
  - 适用 runbook 的全部 fail-closed、reconciliation、secret redaction、日志审计和停止条件。
  - 48 小时 soak 只能在 Market canary、受控归零和 full reconciliation 全部 PASS 后启动。
```

该批准是按 runbook 前置条件生效的分阶段批准，不是立即开启交易的授权。记录批准时 Gate A
`gate-a-v3-20260810T113800Z` 与 `gate-a-stream-v3-20260810T113800Z` 仍在运行；四个
Adapter flag 继续保持 Gate A 的公共只读配置。执行每个 mutation gate 时必须记录实际订单、
最大名义价值、UTC 窗口和独立日志审计，但不得记录凭据或完整账户标识。

### 6.4 Gate A v3 正式观察（失败，证据保留）

```yaml
decision: FAIL
restAndMetadataRunId: gate-a-v3-20260810T113800Z
restAndMetadataStartedAtUtc: 2026-08-10T11:40:13.521199Z
restAndMetadataResult: INCOMPLETE_NO_SUMMARY_STOPPED_AFTER_STREAM_FAILURE
publicStreamRunId: gate-a-stream-v3-20260810T113800Z
publicStreamStartedAtUtc: 2026-08-10T11:40:13.851730Z
publicStreamFailedAtUtc: 2026-08-10T13:06:13.286301Z
publicStreamDurationSeconds: 5159.512
failure: stale ticker payload for ETH/USDT:ticker
runtimeImageDigest: sha256:8c72e1154f002384e781630140e706a581bd15ce5096f538322e403cc608c08f
logAuditDecision: PASS
mutationRequests: 0
mutationEvents: 0
exactSecretMatches: 0
publicStreamRetries: 112
```

- 六流在 OKX Demo WebSocket ping-pong timeout 后收到 CCXT 缓存中的旧 ticker；ETH/USDT
  payload age 超过 120 秒时记录器按契约 fail closed。失败前六流 identity 与 sequence 检查通过。
- 配套 REST/metadata 记录器在六流失败后停止，不生成或补写 summary；两份证据不得拼接。
- Adapter 提交 `c7145d1` 对 ticker 增加 timestamp 必填、120 秒 freshness 过滤和缓存重复
  去重，相关 Adapter 回归测试 `14 passed` 且 Ruff 通过。
- 精确失败窗口日志审计为 PASS：1,940 行，secret/header/signature/anomaly/mutation 均为零。
- 必须按包含 `c7145d1` 的当前 commits 重建最终 Broker Runner 镜像并记录新 digest，随后使用
  两个全新 run ID 从零重跑 Gate A；旧镜像或当前失败窗口不得继续使用。
- 用户于 `2026-08-10T13:57:40Z` 后确认构建完成。新镜像
  `sha256:f81821fac2e3288d9a94ceab8c9df350e5dae3d644c3ff035899a7cb4825af92`
  已于 `2026-08-10T14:16:07Z` 前部署到原 `algo-trader-broker-runner`；镜像内验证
  `ccxt==4.5.56`、`aiohttp==3.14.3` 和 ticker freshness/duplicate filter。新构建的
  CCXT Adapter wheel SHA-256 为
  `7f2e3695b0d0114fd135c1a46d74201ef54b2dd3ffbcc5b98b5999d85587763e`，CCXT wheel
  SHA-256 保持 `1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d`。

### 6.5 Gate A v4 正式观察（失败，证据保留）

```yaml
decision: FAIL
restAndMetadataRunId: gate-a-v4-20260810T142100Z
restAndMetadataStartedAtUtc: 2026-08-10T14:21:21.681215Z
restAndMetadataFailedAtUtc: 2026-08-10T14:40:51.745708Z
restAndMetadataFailure: maximum continuous outage exceeded
restAndMetadataSamples: 15
restAndMetadataTransientFailures: 5
restAndMetadataMaxConsecutiveFailures: 3
publicStreamRunId: gate-a-stream-v4-20260810T142100Z
publicStreamFailedAtUtc: 2026-08-10T15:07:49.412929Z
publicStreamDurationSeconds: 2787.471
publicStreamFailure: maximum continuous gap exceeded for BTC/USDT:ticker
runtimeImageDigest: sha256:f81821fac2e3288d9a94ceab8c9df350e5dae3d644c3ff035899a7cb4825af92
logAuditDecision: PASS
logAuditLines: 570
mutationRequests: 0
mutationEvents: 0
exactSecretMatches: 0
publicStreamRetries: 142
```

- REST/metadata 记录器在最后一次成功样本后连续三次达到 30 秒请求超时，超过 120 秒
  outage 门限并 fail closed；未提高或绕过门限。配对六流随后停止，不能作为 PASS 证据。
- 准确 REST 失败窗口日志审计为 PASS：570 行，secret/header/signature/anomaly/mutation
  均为零。两份 FAIL summary 和原始 evidence 保持不变。
- 日志确认正式六流之外，常驻 `algo-trader-market-data`（`172.21.0.43`）还维护
  BTC/ETH ticker 消费流；这是完整平台的正常消费者，不应通过停止依赖服务规避。
- 同一 CCXT Pro exchange 同时承载 REST 与全部 WebSocket iterator。失败窗口内 OKX Demo
  WebSocket 多次集中发生 ping-pong timeout/reconnect；隔离只读探测中 BTC snapshot 曾耗时
  21.553 秒，其余连续六轮 BTC/ETH snapshot 均恢复为 2.689 秒以内。
- Adapter 已准备把 REST 与 WebSocket 拆分为两个独立、均强制 OKX Demo sandbox 的 CCXT
  exchange，避免 WS reconnect 阻塞 REST semaphore/事件循环边界；验证器同时增加仅包含固定
  route、绝不包含 payload 的超时标注。Adapter `39 passed`、相关验证器 `8 passed`、Ruff PASS。
- 该 Adapter 改动进入正式镜像并记录新 digest 前不得启动 Gate A v5；新一轮仍必须在完整平台
  消费者运行的条件下，从两个全新 run ID 同步观察四小时。
- 用户已完成包含 Adapter `c9a7893` 的最终镜像构建；新镜像 digest 为
  `sha256:cd40ad7346b30d709447924768bef656f6f5a99dc57fef68a67a57666f6985fb`。
  镜像内核验 Adapter `0.1.0`、CCXT `4.5.56`、aiohttp `3.14.3` 且
  `rest_ws_isolated=true`。同次 wheelhouse SHA-256：Adapter
  `31ec9c5614b885cf5fd45db7e9884bab531dc1133d0f677ff18cd0c7761c9dbc`、CCXT
  `1c6dc6a6f7a7f98d4db40c904f9c2f656e4a6c0dba287faf9469c98f17238b9d`、Broker SDK
  `f9d111923f6ddc16417125f3fbe40afb380ce75a9a78ff4bc0362d17c0bc3e13`。

### 6.6 Gate A v5 正式观察（失败，证据保留）

```yaml
decision: FAIL
restAndMetadataRunId: gate-a-v5-20260810T234000Z
restAndMetadataStartedAtUtc: 2026-08-10T23:40:08.355818Z
restAndMetadataResult: INCOMPLETE_NO_SUMMARY_STOPPED_AFTER_STREAM_FAILURE
publicStreamRunId: gate-a-stream-v5-20260810T234000Z
publicStreamStartedAtUtc: 2026-08-10T23:40:08.592184Z
publicStreamFailedAtUtc: 2026-08-10T23:54:41.520990Z
publicStreamDurationSeconds: 873.006
failure: maximum continuous gap exceeded for ETH/USDT:trade
runtimeImageDigest: sha256:cd40ad7346b30d709447924768bef656f6f5a99dc57fef68a67a57666f6985fb
logAuditDecision: PASS
logAuditLines: 320
mutationRequests: 0
mutationEvents: 0
exactSecretMatches: 0
publicStreamRetries: 4
```

- ETH/USDT trade 最后事件为 `2026-08-10T23:52:41.333326Z`，随后真实无成交超过
  120 秒而触发原连续 gap 规则；同一 OKX public WS 上 BTC/ETH ticker 与 BTC trade 持续
  更新，两个 bar 流和 REST/metadata 同样健康，因此本次不是 transport outage。
- 配对 REST 记录器已停止，本轮六条流全部清理；FAIL summary、原始 evidence 和准确窗口
  PASS 日志审计保持不变，不续跑或拼接。
- Trade 是业务事件而非 heartbeat。记录器现仅对共享 public WS 的 ticker 和独立 business WS
  的 bar 强制连续 gap；trade 仍逐条强制 identity、sequence 和 120 秒 payload freshness，并在
  四小时结束时要求至少两个真实事件。该修订不会放宽 ticker/bar 的网络 liveness 门禁，也不会
  接受缓存或伪造 trade。

仍为 HOLD 的项目：

1. Gate A v5 已失败，正在等待公共流记录器的 trade liveness 语义修订完成测试并从零重跑。Gate B、Gate D/E/F mutation canary 和 48 小时 soak 尚未完成。Gate C–F 已获得按第 6.3 节约束生效的分阶段人工批准，但任何前序 gate 未通过时不得执行后续 mutation。
2. 全量核心套件仍有两个非 Phase 4 失败：ProjectX MLL reason code 期望不一致，以及 latest-price bar source 期望 `bar_close_1s`、实际 `bar_close_5s`。

### 6.7 实际部署 Gate A 累计观察（PASS）

用户于 2026-08-11 明确批准 Gate A/B 使用“累计通过审计的有效观察时长达到 4 小时”口径，
不要求单个 run 连续四小时。失败、零样本、非 `trading_ready` 或六流 freshness/gap 不合格的
区间均不计时；所有原始 evidence 和 FAIL summary 保持原样，不续跑、不拼接、不改写。

- 累计账本：`logs/phase4/gate-a-cumulative/ledger.json`。
- 七个已审计 PASS segment 合计 `14642.207421` 秒，超过要求的 `14400` 秒。
- 每个 segment 的覆盖日志审计均为 PASS；合计口径要求
  `exactSecretMatches=0`、`sensitiveHeaderMatches=0`、`signedMaterialMatches=0`、
  `mutationRequests=0`、`mutationEvents=0`，且三类 anomaly event 均为零。
- 六流 `gate-a-stream-real-v8-20260811T141600Z` 独立完成 `14400.022` 秒并 PASS；
  ticker/bar gap、payload freshness、identity、sequence 与真实 trade 数量均满足预算。
- 最后累计区间使用 REST `gate-a-real-v13-20260811T181200Z` 与六流
  `gate-a-stream-real-v9-20260811T182700Z` 的共同健康窗口，日志审计 PASS。
- 进入 Gate B 前实测 Runner `healthy`、连接状态 `trading_ready`、
  `executionTargetId=okx-spot-demo-paper-1`；open orders、executions、completed orders、
  reconciliation orderUpdates/fills 均为空。账户既有 BTC/ETH 资产按设计作为 external baseline
  保留，不构成 Adapter 或 Gate 切换阻断。

Gate A 结论：`PASS`。Gate B 已使用新的 REST/private 与六流记录器从零开始累计，Gate C–F
仍须等待 Gate B 累计四小时和零 mutation/secret 审计 PASS。

### 6.8 实际部署 Gate B 累计观察与 Gate C probe（PASS）

- Gate B 累计账本：`logs/phase4/gate-b-cumulative/ledger.json`，23 个精确健康区间合计
  `14506.630403` 秒，超过要求的 `14400` 秒，结论 `PASS`。
- 失败、零样本、非 `trading_ready`、六流失败以及 Broker Runner 重启窗口均未计时；原始
  evidence 保持不变。每个累计区间均有独立日志审计，secret/header/signature/anomaly/mutation
  均为零。
- Gate B 私有采样持续确认 `executionTargetId=okx-spot-demo-paper-1`，balances=6、positions=2，
  open orders、executions、orderUpdates、fills 全为零；既有 BTC/ETH external baseline 保留。
- Gate C 证据目录：`logs/phase4/gate-c-20260812T050000Z`。离线 Adapter 订单映射和量化测试
  `16 passed`；在线仅执行 manifest、connection、metadata、reconciliation、account summary、
  positions 和 open orders 等鉴权只读请求。
- Gate C 确认 OKX Demo/PAPER、sandbox=true、live=false、simulated trading header=true、Spot
  instruments 仅为 `BTC-USDT`/`ETH-USDT`，fee tier 与余额可用值均成功读取；reconciliation
  orderUpdates/fills 为零，日志审计 `PASS` 且 mutation=0。

Gate B 与 Gate C 结论：`PASS`。下一步按第 6.3 节已批准约束执行 Gate D 单个 BTC/USDT
最小、远离盘口 GTC Limit submit/cancel；单笔名义价值不超过 10 USDT。

### 6.9 Gate D 实际部署链路预检（BLOCKED，已修复待重建）

- Gate D mutation 前预检发现 Orders/OMS 的提交与撤单仍只调用 legacy
  `place_stock_order` / `cancel_order`，而 CCXT Crypto Adapter 明确只实现 Broker V2
  `/broker/v2/orders` 与 `/broker/v2/orders/cancel`。直接调用 Runner 会绕过 OMS 持久化，不能满足
  runbook 的“OMS/REST/WS 都为 SUBMITTED”，因此未执行任何 canary mutation。
- 已补齐共享 `BrokerRunnerClient` 的 V2 submit/cancel 方法，并在 Orders service 中仅当当前
  Adapter 为 `ccxt_crypto` 时编译 Broker-neutral V2 payload；统一使用 `BTC/USDT` / `ETH/USDT`
  标准 symbol、`crypto-spot:*-USDT:OKX` instrument、`OKX` venue、
  `okx-spot-demo-paper-1` target、`positionEffect=AUTO` 与 `reduceOnly=false`。
- V2 acknowledgement 会校验 command/client/target/instrument/order identity；OMS 在 mutation 前
  持久化 broker-neutral identity，取消时使用同一 target/instrument/order id，且不再调用 legacy
  open-orders/cancel endpoint。既有 IBKR/Alpaca 路由保持不变。
- 验证：Orders 全套 `166 passed`；共享 SDK V2 client 定向测试 `1 passed`；Ruff PASS。

Gate D 仍为 `BLOCKED_PENDING_REBUILD`。必须先提交上述两个仓库的代码、重建并重启实际 Orders
服务，确认部署工件后才执行已经批准的单个 BTC/USDT Limit submit/cancel；本节不提前标记 Gate D
PASS。

### 6.10 Gate D 首次实际 canary（FAIL，已安全撤单）

- Orders 重启后通过原 `/orders` API 提交唯一一个 BTC/USDT BUY GTC Limit：quantity `0.001`
  BTC、price `5000` USDT、notional `5` USDT；提交前盘口约 `63732.3/63810.7`，订单远离盘口且
  不超过 10 USDT 上限。
- OKX Demo 接受订单 `3825656525608800256`，但 Adapter 的 V2 acknowledgement 因本机时间比
  交易所 `uTime` 略早而生成 `availableAt < eventTime`，Broker DTO 返回 422；OMS 因此把本地记录
  `id=1` 标为 `Rejected`，没有绑定 broker order id。该结果不满足 OMS/REST/WS 同为 SUBMITTED，
  Gate D 判定 `FAIL`，未重提。
- 随后的 target-scoped reconciliation 找到该远端订单且 fills=0。为避免风险扩大，使用已确认的
  target/instrument/broker order id 直接执行一次恢复性 V2 cancel；返回 `CANCELLED`。最终
  reconciliation：open orders=0、fills=0、USDT CASH/AVAILABLE 均恢复 `5000`，BTC/ETH external
  baseline 未变化。
- 根因修复：V2 mapping 的 observation time 现在取 `max(local now, provider event time)`，确保
  `availableAt` 永不早于 `eventTime`；Adapter 全套 `43 passed`，新增文件和 mapping Ruff PASS。

Gate D 仍为 `FAIL_PENDING_RUNNER_RESTART`，Gate E/F 不得执行。提交 Adapter 修复并重启原
Broker Runner 后，才可在同一 5 USDT/单订单约束下创建新的 Gate D run；本次失败证据不得改写。

- 后续 Gate D v2 在重启后仍复现相同 clock invariant；OKX Demo order
  `3825684468431147008` 已以恢复性 cancel 撤销，fills=0、open orders=0。调查确认首次测试只比较
  ISO 字符串，未经过 DTO 的微秒精度规范化，因而遗漏边界。
- 二次修复先生成规范化 `eventTime` 字符串，再由该精确值计算 `availableAt`，测试直接调用
  `BrokerOrderUpdateV2.model_validate` 验证；Adapter 全套仍为 `43 passed`、Ruff PASS。Gate D v2
  保持 FAIL，不计入 Gate PASS。

### 6.11 Gate D v3 实际 submit/cancel（PASS）

- Broker Runner 于 `2026-08-12T23:24:18.638917Z` 重启后确认活动 Adapter 为
  `ccxt_crypto`，connection state=`trading_ready`，环境为 OKX Demo/PAPER，
  `sandbox=true`、`live=false`、`x-simulated-trading=true`，execution target 为
  `okx-spot-demo-paper-1`。容器内 `BrokerOrderUpdateV2.model_validate` 与
  `availableAt >= eventTime` 均为 PASS。
- 重启后 open/executions/completed 三个读取接口均以 HTTP 200 在约 `5–17 ms` 返回，确认
  reconciliation 快照修复已被运行进程加载。mutation 前 reconciliation 的 open orders、
  orderUpdates、fills、executions 均为零，USDT CASH/AVAILABLE 均为 `5000`。
- run `gate-d-v3-20260812T233000Z` 通过原 Orders/OMS 路径提交唯一一个 BTC/USDT BUY GTC
  Limit：quantity `0.001`、price `5000`、notional `5 USDT`；提交前盘口约
  `63403.0/63403.4`，因此订单明确远离盘口。OMS order `3`、Runner open-orders 与 target-scoped
  reconciliation 均确认远端 order `3827722861319110656` 为 SUBMITTED，fills=0，USDT AVAILABLE
  暂时锁定为 `4995`。
- 随后仅通过原 Orders/OMS 路径撤销该订单；OMS terminal=`Cancelled`，Runner open orders=0、
  executions/fills=0，completed order=`Cancelled`，full reconciliation 的 orderUpdates/fills 均为零，
  USDT CASH/AVAILABLE 均恢复 `5000`，BTC/ETH external baseline 未变化，Runner 仍为
  `trading_ready`。
- 准确 mutation 窗口 `2026-08-12T23:30:20Z–23:31:20Z` 的有效日志审计 PASS：24 行、
  mutation request=2，secret/header/signature/anomaly 全零。首次审计因 Docker socket 权限失败而
  得到零输入 FAIL，该原文件保留且未改写；随后使用独立 `log-audit-valid.json` 完成有效审计。
  完整摘要位于 `logs/phase4/gate-d-v3-20260812T233000Z/summary.json`。

Gate D 结论：`PASS`。Gate E 涉及最小可成交 Limit 与真实 Demo fill，必须继续遵守单次一个订单、
每笔不超过 `10 USDT`、仅 OKX Demo Spot cash 的约束；本节不提前执行或批准 Gate E 结果。

### 6.12 Gate E 首次 Limit fill/恢复（FAIL，资产数量已安全恢复）

- BTC/USDT 通过原 Orders/OMS 路径执行唯一一笔可成交 BUY GTC Limit：quantity `0.0001`、
  limit `63500`，于 `63463.6` 全额成交，notional `6.34636 USDT`；买入 taker fee 为
  `0.0000001 BTC`。随后仅按净增数量 `0.0000999 BTC` 提交反向 SELL Limit，于 `63463.3`
  全额成交，卖出 fee 为 `0.00633998367 USDT`。BTC CASH/AVAILABLE 均恢复到原基线 `1`，
  open orders=0。
- BTC 精确 mutation 窗口 `2026-08-12T23:37:20Z–23:38:55Z` 日志审计 PASS：39 行、
  mutation request=2，secret/header/signature/anomaly 全零。证据位于
  `logs/phase4/gate-e-btc-20260812T233720Z/log-audit.json`。
- ETH/USDT 先提交唯一一笔远离盘口的 BUY GTC Limit：quantity `0.005`、price `1000`、
  notional `5 USDT`；随后通过原 OMS 撤销，零成交、零残留。之后提交可成交 BUY Limit：
  quantity `0.003`、limit `1880`，于 `1879.06` 全额成交，fee=`0.000003 ETH`；仅按净增
  `0.002997 ETH` 提交反向 SELL Limit，于 `1878.73` 全额成交，fee=`0.00563055381 USDT`。
  ETH CASH/AVAILABLE 均恢复到原基线 `1`，BTC 仍为 `1`，open orders=0。
- ETH 精确 mutation 窗口 `2026-08-12T23:50:15Z–23:52:40Z` 日志审计 PASS：55 行、
  mutation request=4，secret/header/signature/anomaly 全零。证据位于
  `logs/phase4/gate-e-eth-20260812T235015Z/log-audit.json`。
- 数量、fill、fee、execution target identity 与 Demo/PAPER 边界均通过，但 full reconciliation
  将已恢复为 `1` 的 BTC/ETH `averagePriceDecimal` 错误覆盖为本轮增量买入价
  `63463.6/1879.06`，没有恢复 mutation 前的 external baseline `63403.3/1875.36`。
  因 cost-basis invariant 失败，本次 Gate E 判定 `FAIL`，Gate F 未启动。
- 根因是 reconciliation 将账户全部现货余额与近期 trade ledger 混合计算；带基础币手续费的
  增量 round trip 即使资产数量恢复，仍会留下微小 trade quantity，并错误覆盖整笔外部资产基线。
  Adapter 提交 `0c329b3` 冻结启动时的 external baseline quantity/cost，只对超过基线的净增量
  加权成本，买入基础币手续费从净增数量扣除；数量回到基线时恢复
  `external-asset-baseline` 成本与分组。定向回归 `5 passed`、compileall 与容器内 Ruff PASS。

Gate E 保持 `FAIL_PENDING_RUNNER_RESTART`。运行进程加载 `0c329b3` 后必须从新的 Gate E run
重新执行最小 fill/恢复并验证成本基线；本次原 evidence 不得改写或补写 PASS。

### 6.13 Gate E v2 Limit fill/恢复（PASS）

- 用户于 `2026-08-13` 明确批准继续 Gate E v2，约束为仅 OKX Demo Spot、单笔不超过
  `10 USDT`。Broker Runner 重建容器后 started=`2026-08-13T00:46:58.438808Z`，活动
  Adapter=`ccxt_crypto`、state=`trading_ready`、host=`OKX Demo`、sandbox=true、live=false、
  x-simulated-trading=true、target=`okx-spot-demo-paper-1`；容器内
  `BrokerOrderUpdateV2.model_validate` 与 `availableAt >= eventTime` PASS。
- mutation 前 BTC/ETH CASH/AVAILABLE 均为 `1`、USDT=`4999.97502694252`、open orders=0；
  本进程冻结的 external baseline cost 分别为 BTC=`63538`、ETH=`1880.61`。
- BTC/USDT 唯一 BUY GTC Limit quantity=`0.0001`、limit=`63600`，于 `63576.2` 全额成交，
  notional=`6.35762 USDT`、fee=`0.0000001 BTC`。按净增 quantity=`0.0000999` 提交唯一反向
  SELL Limit，于 `63587.4` 全额成交，fee=`0.00635238126 USDT`。闭环后 BTC=`1`、
  averagePriceDecimal=`63538`、positionGroupId=`external-asset-baseline`、open orders=0。
- ETH/USDT 先以 quantity=`0.005`、price=`1000` 提交唯一远离盘口的 5 USDT GTC Limit，随后
  通过原 OMS 撤销，零成交、零残留。可成交 BUY Limit quantity=`0.003`、limit=`1885`，于
  `1881.85` 全额成交，fee=`0.000003 ETH`；按净增 quantity=`0.002997` 提交唯一反向 SELL
  Limit，于 `1881.69` 全额成交，fee=`0.00563942493 USDT`。闭环后 ETH=`1`、
  averagePriceDecimal=`1880.61`、positionGroupId=`external-asset-baseline`、open orders=0。
- 最终 BTC/ETH 数量与成本基线均精确恢复，USDT CASH/AVAILABLE=`4999.95167132633`；差额仅由
  已记录的成交价差与交易手续费构成。fills、order identities、execution target 与 Demo/PAPER
  边界一致。
- 精确窗口 `2026-08-13T00:52:40Z–00:59:10Z` 日志审计 PASS：129 行、mutation request=6，
  secret/header/signature/anomaly 全零。证据位于
  `logs/phase4/gate-e-v2-20260813T005240Z/log-audit.json`。

Gate E 结论：`PASS`。下一阶段只能按既有批准执行 Gate F 的最小 Market canary 与受控恢复；
本节不提前记录 Gate F 或 48 小时 soak 结果。
