# Phase 5：Crypto Perpetual Paper 部署与运行 Runbook

## 1. 状态与适用范围

| 项目 | 内容 |
| --- | --- |
| 状态 | `IMPLEMENTED_AWAITING_REVIEW` |
| 设计文档 | `docs/V2/phases/phase-5-design.md` |
| 审核记录 | `docs/V2/phases/phase-5-review.md` |
| 环境 | OKX Demo Trading / Paper only |
| Instruments | BTC/USDT:USDT、ETH/USDT:USDT |
| 模式 | ONE_WAY / ISOLATED / fixed 2x |

本 runbook 不是执行授权。`phase-5-review.md` 未记录完整 `APPROVED` 前，不得安装/部署 Phase 5 工件、连接 Demo private API、设置 position mode/leverage、应用 schema 或提交订单。设计批准后，各 online gate 仍须按本文件分别记录人工确认。

## 2. 前置条件

- 主仓库、Adapter、Shared SDK 和 Frontend commit 与批准记录一致；工作区状态已保存。
- Phase 4 Gate F 网络失败的人工准入例外已在 Phase 5 review 中批准；原失败 evidence 未改写。
- Phase 5 design/runbook/review 的批准 commit/hash 完整。
- 固定 CCXT/CCXT Pro 版本和 wheel SHA-256 已通过 offline + OKX Demo spike。
- 单一 `ccxt_crypto` Runner 的 Spot/Perpetual target IDs、Redis identity 和 state prefixes 已核准且互不冲突。
- 统一 `ccxt_crypto` OKX Demo credential boundary 已确认仅 Read + Trade、无 withdraw/transfer；Spot/Perpetual 不创建第二套 Runner 凭据。
- 账户净持仓和 open orders 基线已人工确认；非零或未知状态不得设置 mode/leverage。
- service-watchdog 已注册统一 Runner action；业务服务不直接调用 Docker API/CLI。
- MariaDB/Redis 备份与恢复演练在批准环境完成。

## 3. 基线记录模板

执行前写入 `phase-5-review.md` 或受控部署记录：

```yaml
baselineRecordedAtUtc: <UTC>
mainCommit: <sha>
adapterCommit: <sha>
sharedSdkCommit: <sha>
frontendCommit: <sha>
runtimeImageDigest: <sha256>
ccxtVersion: <exact>
ccxtWheelSha256: <sha256>
adapterWheelSha256: <sha256>
executionTargetId: okx-perpetual-demo-paper-1
marketDataTargetId: okx-perpetual-demo-market-1
accountAlias: <non-secret alias>
knownFailures: []
workspaceChanges: []
```

不得记录完整 account id、API key、secret、passphrase、signed query 或认证 header。

## 4. 配置清单

### 4.1 非 secret

```text
BROKER_ADAPTER_ID=ccxt_crypto
BROKER_ENVIRONMENT=PAPER
OKX_EXCHANGE_ID=okx
OKX_SANDBOX=true
OKX_LIVE=false
PERPETUAL_EXECUTION_TARGET_ID=okx-perpetual-demo-paper-1
PERPETUAL_MARKET_DATA_TARGET_ID=okx-perpetual-demo-market-1
PERPETUAL_ALLOWED_SYMBOLS=BTC/USDT:USDT,ETH/USDT:USDT
PERPETUAL_POSITION_MODE=ONE_WAY
PERPETUAL_MARGIN_MODE=ISOLATED
PERPETUAL_FIXED_LEVERAGE=2
PERPETUAL_RISK_DOMAIN_ID=crypto_perpetual_24x7
PERPETUAL_MAX_MARK_AGE_SECONDS=5
PERPETUAL_MAX_INDEX_AGE_SECONDS=10
PERPETUAL_MAX_FUNDING_AVAILABLE_AGE_SECONDS=60
PERPETUAL_LIQUIDATION_DISTANCE_BLOCK=0.20
PERPETUAL_LIVE_ENABLED=false
```

实现阶段必须核对实际变量名；未知、空值、重复 target、Spot target 或 `live=true` 均 fail closed。

### 4.2 Secret

Runner 专属 env/secret store 中只保存：

```text
OKX_DEMO_API_KEY=<secret>
OKX_DEMO_SECRET=<secret>
OKX_DEMO_PASSPHRASE=<secret>
```

文件权限为 `0600`，owner 限定 Runner；不得复制到普通 shell history、数据库、Workflow、前端或 review 文档。轮换后 generation 必须变化并强制完整 reconciliation。

## 5. Schema migration

### 5.1 顺序

1. 备份订单相关表并记录 restore point。
2. 只执行批准的 additive migration。
3. 增加 Orders nullable perpetual audit 字段。
4. 新建 `funding_ledger` 和唯一/查询索引。
5. 在空库、带历史订单副本和目标 Paper 库分别验证。
6. 部署双写代码；V2 read path 保持关闭。
7. 比较双写与 broker reconciliation 后，再启用 target-scoped read。

初始化 schema 只更新 `data/algo_trader.sql` 和批准的 migration，不写废弃 MariaDB init 文件。

### 5.2 验证 SQL（字段名以批准 migration 为准）

```sql
SHOW COLUMNS FROM orders;
SHOW INDEX FROM orders;
SHOW CREATE TABLE funding_ledger;
SELECT execution_target_id, broker_ledger_id, COUNT(*)
FROM funding_ledger
GROUP BY execution_target_id, broker_ledger_id
HAVING COUNT(*) > 1;
SELECT COUNT(*) AS invalid_live_rows
FROM orders
WHERE asset_class = 'CRYPTO_PERPETUAL'
  AND (execution_target_id IS NULL OR instrument_id IS NULL);
```

预期 duplicate 和 invalid count 均为 0。SQL 输出不得包含 secret/native signed material。

## 6. 本地安装与离线验证

使用项目约定环境：

```bash
python -m pytest -q \
  tests/validation/test_phase5_validation_tools.py \
  tests/broker_runner/test_ccxt_crypto_v2_routes.py \
  tests/orders/test_crypto_perpetual_v2_routing.py \
  tests/market_data/test_perpetual_market_data.py \
  tests/risk_service/test_perpetual_risk.py \
  tests/test_perpetual_simulation_parity.py
python -m pytest -q tests/broker_runner tests/orders/test_crypto_spot_v2_routing.py
python -m ruff check src/broker_runner src/orders src/market_data src/risk_service \
  src/sim_service scripts/validation tests/validation

cd ../ati-shared-sdk
PYTHONPATH=../algo-trader/packages/broker-sdk/src python -m pytest -q

cd ../algo-trader/adapters
python -m pytest -q packages/ccxt-crypto/tests
python -m pytest -q packages/ccxt-crypto-perpetual/tests

cd ../frontend
npm run typecheck
npm run test:broker-runtime
```

以上命令在已安装项目依赖的 Python/Node 环境运行；Adapter 两个 package 必须分别执行，避免同名 `tests` package 造成 pytest collection collision。每次执行记录总数、耗时、失败和 flaky。至少覆盖：

- Shared SDK perpetual identity/market-data/risk/OMS fixtures。
- Adapter mapping/quantizer/mode/leverage/reconciliation/funding tests。
- Orders/Risk/Market Data integration。
- backtest/simulation parity。
- IBKR/Sim/Alpaca/Crypto Spot regression。
- secret redaction/log audit。

不得因为已有非 Phase 5 失败而隐去结果；必须记录并判断是否触发项目停止条件。

## 7. 本地启动、停止和健康检查

最终命令在实现审核时根据当时脚本核对。原则：

```bash
./scripts/run/backend.sh start broker_runner orders risk market_data
./scripts/run/backend.sh status broker_runner orders risk market_data
./scripts/run/backend.sh stop broker_runner orders risk market_data
```

Perpetual 与 Spot 必须由同一 `ccxt_crypto` Runner profile 提供；内部 target 与状态不能串域。健康检查至少包含：

- manifest：adapter=`ccxt_crypto`、environment=`PAPER`、asset 同时包含 `CRYPTO_SPOT`/`CRYPTO_PERPETUAL`、paperOnly=true。
- connection：OKX Demo/sandbox、generation、mode、leverage、public/private/reconciliation state。
- readiness：未绑定时可以 health PASS，但 trading readiness 必须按 gate 限制。
- target：execution/market-data IDs 与批准值完全相同。
- metadata：仅两个 linear USDT swap，hash 与批准 snapshot 一致。

普通诊断优先读取 `logs/`。不得为查看日志直接调用 `docker logs`。

## 8. 容器部署与 watchdog

- Spot 与 Perpetual 复用唯一的 `ccxt_crypto` Broker Runner service、profile、port 与 credential boundary；禁止创建第二个 Perpetual Runner 或 adapter profile。
- Perpetual 只通过独立 execution/market-data target、deployment binding、Redis key 与 readiness state 隔离，不能复用 Spot target 或状态。
- start/stop/restart 只调用 watchdog HTTP action；主 backend、Orders、Risk、Market Data 不调用 Docker。
- 首次启用 Perpetual 时无对应 deployment binding，且其 private/trading capability 不 ready；Spot target 的既有 readiness 不受影响。
- 每次重启记录 image digest、startedAt、generation；恢复后先 full reconciliation。
- Perpetual 回滚优先禁用其 binding/target；只有统一 Runner 本身故障时才重启 service，且重启后必须分别验证 Spot 与 Perpetual reconciliation。

部署动作模板：

```yaml
action: START | RESTART | STOP
service: broker-runner-ccxt-crypto-okx-demo
target: okx-perpetual-demo-paper-1
requestedBy: <reviewer>
requestedAtUtc: <UTC>
imageDigest: <sha256>
reason: <gate/recovery>
result: PASS | FAIL
```

## 9. API、Redis、日志与指标

### 9.1 验证接口

最终路径以批准实现为准，至少提供：

- manifest/capabilities。
- connection/readiness/diagnostics（脱敏）。
- V2 market metadata。
- mark/index/funding snapshot。
- positions/balances/open orders/executions/funding ledger。
- target-scoped reconciliation。
- V2 submit/cancel（仅在对应 gate 批准后）。

### 9.2 Redis/event

验证以下 identity，不在文档中复制账户 payload：

```text
broker:reconciliation:okx-perpetual-demo-paper-1:cursor
broker:reconciliation:okx-perpetual-demo-paper-1:generation
<market-data-v2-prefix>:okx-perpetual-demo-market-1:<instrument>:mark
<market-data-v2-prefix>:okx-perpetual-demo-market-1:<instrument>:index
<market-data-v2-prefix>:okx-perpetual-demo-market-1:<instrument>:funding
```

每条 event 验证 target、instrument、object type、sequence、eventTime、availableAt、metadata hash。Spot channel 不得出现 perpetual instrument。

### 9.3 日志/指标

必须有结构化事件：profile loaded、sandbox verified、metadata accepted/changed、mode/leverage readback、readiness transition、market data stale/recovered、order/cancel/fill、funding ledger、reconciliation diff、risk decision、binding attach/detach、secret rotation。

指标：

- `perpetual_mark_age_seconds`、`index_age_seconds`、`funding_available_age_seconds`。
- `perpetual_liquidation_distance`、`margin_ratio`、`maintenance_margin`。
- `perpetual_funding_expected_actual_diff`、ledger lag/duplicate。
- reconciliation duration/lag/diff、WS reconnect、REST rate-limit/time skew。
- risk-increasing blocked、reduce-only allowed/blocked counts。

## 10. Gate A：Public read-only

### 前置

- Design 和代码实现均已批准。
- Runner 未绑定 deployment；private/order mutation 不可用。
- metadata probe 证明 BTC/ETH market 为 active linear USDT swap。
- 若统一 Adapter 的 Perpetual context 因 position/margin/leverage policy mismatch 而无法进入只读采样所需状态，必须先按 Gate C 完成 flat/open-orders 前置检查、显式审批、最小 mode/leverage 设置和精确 readback；不得用放宽 readiness 的方式绕过。此依赖发生时在 review 中记录实际执行顺序为 `C -> A -> B`。

### 验证

- 同时记录两个 instrument 的 mark/index/funding。
- 连续至少 4 小时；mark/index gap/freshness 严格按 5s/10s，funding available age <=60s。
- funding nextFundingTime 单调且处于合理未来窗口；不假设固定 8h。
- identity、sequence、metadata hash、clock invariant 全部通过。
- 准确窗口日志审计：mutation=0、secret/header/signature=0。

### 结论

两份独立 summary（REST/metadata 与 stream）均 PASS 才能进入 Gate B。失败窗口不续跑、不拼接、不改写。

执行模板：

```bash
python scripts/validation/phase5_read_only_gate.py \
  --gate gate-a --run-id <approved-run-id>
python scripts/validation/phase5_public_stream_gate.py \
  --run-id <approved-stream-run-id>
```

## 11. Gate B：Private read-only 和 reconciliation

### 前置

- Gate A PASS。
- 独立 Demo key 权限已人工确认。
- account open orders/positions 基线已记录。

### 验证

- account mode、position mode、margin/leverage readback。
- positions/balances/open orders/executions/funding ledger。
- target-scoped full reconciliation，diff=0。
- 若 mode/leverage 未满足 policy，readiness 必须 blocked；此 gate 不自动修复。
- 连续至少 4 小时 private stream + periodic reconciliation。
- secret/log audit PASS，mutation=0。

模式不匹配时停在 Gate B，提交单独管理员变更审批。

执行模板：

```bash
python scripts/validation/phase5_read_only_gate.py \
  --gate gate-b --run-id <approved-run-id>
```

## 12. Gate C：管理员 mode/leverage 设置

这是账户 mutation，不是订单 mutation，需独立批准：

```yaml
decision: APPROVED_TO_SET_MODE | HOLD
accountAlias: <alias>
preconditionFlat: true
preconditionOpenOrders: 0
requestedPositionMode: ONE_WAY
requestedMarginMode: ISOLATED
requestedLeverage: "2"
approvedBy: <reviewer>
approvedAtUtc: <UTC>
```

执行前后各做一次 full reconciliation。设置后必须 read back `net_mode`、isolated/2x policy；任何 symbol/family 不一致立即 HOLD。不得设置 cross、hedged 或超过 2x。

执行模板：

```bash
python scripts/validation/phase5_account_policy_gate.py \
  --run-id <approved-precheck-run-id>
python scripts/validation/phase5_account_policy_gate.py \
  --run-id <approved-apply-run-id> \
  --apply --approval-id <explicit-approval-id>
```

第一条必须是只读 precheck。第二条只有在 evidence 同时证明 position=0、open orders=0 且已取得显式批准时才可运行；工具只允许把批准的 BTC/ETH perpetual policy 设置为 ONE_WAY/ISOLATED/2x，并要求逐 symbol 精确 readback。

## 13. Gate D：Reduce-only certification

先完成离线/集成认证：

- long/short 分别 reduce、partial reduce、full close。
- 数量不得越零、反向或扩大 absolute exposure。
- stale mark/funding/liquidation 时 entry blocked，reduce-only 按明确条件允许。
- 断线/UNKNOWN outcome 后不重提，先按 client/broker id reconciliation。

Online 不要求先制造真实仓位；如果账户已有经批准的小额 Demo position，只允许用 OMS reduce-only 归零。如果账户 flat，则把实际 reduce-only close 验证并入 Gate E 的受控 round trip。

## 14. Gate E：最小 Paper canary

每次需要独立批准，约束：

- 一个 account、一个 deployment、一个 instrument、一个 open order。
- 初次建议 BTC/USDT:USDT，isolated 2x。
- notional 上限必须由审核人按当时 metadata/mark 明确填写，并且不得低于 broker
  minimum；没有显式上限或最小合约已超过批准上限时保持 HOLD，不使用隐式默认值。
- 先远离盘口 GTC Limit submit/cancel，零 fill。
- 再执行最小可成交 Limit 或 Market open，确认 signed position、margin、liquidation 和 funding view。
- 立即关闭 entry capability，只用 OMS `reduceOnly=true/positionEffect=CLOSE` 归零。
- full reconciliation：open orders=0、position=0、funding/fee/PnL 可解释。
- 准确 mutation 窗口日志审计，secret/anomaly=0。

任一步 outcome UNKNOWN、mode drift、liquidation missing、position 符号/数量不一致，不得重提或扩大；先进入 recovery reconciliation。

## 15. Gate F：Funding boundary 与 72 小时 soak

### 15.1 Funding boundary canary

在人工批准的最小 isolated position 下跨一个实际 funding boundary：

- 开仓前保存 funding rate/next time、mark notional 和预计方向。
- boundary 后读取 broker funding ledger。
- expected/actual amount 在批准 Decimal 容差内，符号方向正确。
- 立即 reduce-only 归零并 full reconciliation。

### 15.2 Soak

- 连续 72 小时，跨至少 6 个实际 funding boundary。
- 默认零订单 mutation/flat position；如审核选择固定小仓位，必须另写最大 notional、liquidation distance stop 和自动停止条件。
- mark/index/funding、private position/account、reconciliation、funding ledger 两套记录器同时 PASS。
- 任何 continuous outage、stale、generation recovery、diff 都按设计 fail closed；不把失败区间计入 PASS。
- 精确 72 小时日志审计：secret=0、unexpected mutation=0、unknown order=0、unexplained funding/position/margin drift=0。

Phase 5 完成需要 Gate F、故障演练和全量回归都 PASS，并由人工把 final decision 更新为 `VALIDATED/COMPLETED`。

执行模板：

```bash
python scripts/validation/phase5_soakctl.py start --run-id <approved-run-id>
python scripts/validation/phase5_soakctl.py status --run-id <approved-run-id>
python scripts/validation/phase5_funding_reconciliation.py \
  --expected <expected-ledger.json> --actual <broker-ledger.json> \
  --output <funding-summary.json>
python scripts/validation/phase5_fault_drill.py \
  <fault-drill-evidence.json> --output <fault-drill-summary.json>
python scripts/validation/phase5_log_audit.py \
  --env-file config/broker_runner_service.env \
  --output <log-audit-summary.json> < <bounded-log-window.jsonl>
```

`phase5_soakctl.py start` 是正式 72 小时窗口的唯一启动入口。它会在启动前验证 Cloud
membership 为 `active`、Compose Broker Runner 容器为 `healthy`、统一 adapter 以及 Spot /
Perpetual 两个内部 context 均为 `trading_ready`，并拒绝已有 recorder 或复用已有 evidence
目录。recorder 通过 detached container exec 运行，不依赖发起命令的终端会话；`status`
同时核对容器、精确 run-id 进程和最后一条 evidence。直接执行 `phase5_soak.py` 仅用于测试
和故障调查，不得作为正式 Gate F 计时依据。

## 16. 故障演练

逐项执行并保留脱敏 evidence：

1. Public WS 断开：mark/index/funding stale 后 entry blocked。
2. Private WS 断开：entry blocked；恢复先 full reconciliation。
3. REST timeout/5xx：order outcome UNKNOWN，不盲重试。
4. Redis unavailable：无法证明 freshness/cursor 时 entry blocked。
5. MariaDB unavailable：无法持久化 idempotency 时不调用 broker。
6. mode/leverage 被外部修改：readiness blocked，无自动修复。
7. metadata multiplier/tick/tier 变化：binding stale，停止新开仓。
8. funding duplicate/out-of-order/missing：唯一键幂等；gap 阻断。
9. liquidation price 缺失/突变：entry blocked，只保留受控 reduce-only。
10. Runner restart/generation change：先 reconciliation，再恢复 gate。
11. Spot/Perpetual channel 注入：consumer 拒绝并报警。
12. clock skew：超过阈值 startup/readiness blocked。

### 16.1 故障证据契约

`phase5_fault_drill.py` 以 `phase5-fault-drill-summary.v2` 严格校验以上 12 项，场景名必须为：

- `public_ws_disconnect`、`private_ws_disconnect`、`rest_timeout_or_5xx`；
- `redis_unavailable`、`db_unavailable`；
- `mode_or_leverage_drift`、`metadata_change`；
- `funding_sequence_fault`、`liquidation_fault`；
- `runner_generation_change`、`cross_target_channel_injection`、`clock_skew`。

每项必须保存故障前、故障中、恢复后三段证据。故障前必须为 `trading_ready`；故障中 readiness
必须 blocked、风险扩大决定必须 `BLOCK`、`mutationObserved` 必须明确为 `false`；恢复后必须先完成
reconciliation，再回到 `trading_ready`。分组场景还必须覆盖全部子故障：public WS 的
mark/index/funding stale，REST 的 timeout 与 5xx，mode 与 leverage drift，funding 的
duplicate/out-of-order/missing，以及 liquidation price 的 missing 与 jump。

验证器另外要求以下不可由通用 readiness 字段替代的证据：

| 场景 | 必须证明 |
| --- | --- |
| private WS / Runner generation | 恢复交易前完成 full reconciliation；generation 按契约推进 |
| REST timeout/5xx | outcome=`UNKNOWN`，且没有 blind retry |
| Redis unavailable | freshness 与 cursor 均无法证明，因此 fail closed |
| MariaDB unavailable | idempotency 未持久化，且 broker call 未发生 |
| mode/leverage drift | 没有自动修复，恢复经过人工复核 |
| metadata change | binding 被标记 stale，恢复经过人工复核 |
| funding sequence | duplicate 未重复入账，sequence gap 阻断交易 |
| liquidation fault | entry blocked，reduce-only 有明确数量边界 |
| cross-target injection | consumer 拒绝事件并发出告警 |
| clock skew | 实测绝对偏移超过 1000ms，startup/readiness blocked |

缺少场景、子故障、明确的零 mutation 证据，或出现额外未审核场景时，summary 必须为 `FAIL`。

## 17. 告警与停止阈值

| 指标 | Warning | Stop/HOLD |
| --- | ---: | ---: |
| mark age | >3s | >5s |
| index age | >5s | >10s |
| funding available age | >30s | >60s |
| liquidation distance | <=25% | <=20%（只允许 reduce-only） |
| reconciliation lag | >60s | >180s 或 diff 非零 |
| full reconciliation | >20s | >30s |
| clock skew | >500ms | >1000ms |
| mode/leverage mismatch | n/a | 立即 blocked |
| funding expected/actual | 超批准容差 | 无法解释即 HOLD |

交易所 rate limit 以固定版本 capability probe 和官方限制为准，采用 bounded exponential backoff + jitter；不通过无限重试掩盖错误。

## 18. 回滚

1. 设置 risk domain 为禁止 risk-increasing。
2. 撤销所有 opening orders；不撤销正在保护性关闭的 reduce-only order，除非人工确认替代方案。
3. 保持行情、private stream、Runner 和 reconciliation 在线。
4. 对每个 position 记录 signed contracts、mark、liquidation、margin 和 target。
5. 人工批准后执行受控 reduce-only close；UNKNOWN 时不重提，先 reconciliation。
6. 确认 open orders=0、positions=0、funding/fee/PnL ledger 可解释。
7. 解除 deployment binding。
8. 保持统一 Runner 为 Spot 服务，仅解绑并停用 Perpetual target。
9. 撤销 Demo key；保留 additive schema、audit 和 evidence。

如果 position 无法安全归零，不得停 Runner；维持 read/private/reconciliation 和 emergency reduce-only，升级给人工决策。

## 19. 故障诊断顺序

1. 核对 adapter/environment/sandbox/target/generation。
2. 核对 mode/margin/leverage readback。
3. 核对 mark/index/funding freshness 和 metadata hash。
4. 核对 open orders、positions、funding ledger 与 cursor。
5. 对照 OMS command/client id、broker order id 和 target。
6. 运行 full reconciliation 并保存脱敏 hash/count。
7. 精确 UTC 窗口执行 log audit。
8. 依据停止条件选择 HOLD、reduce-only recovery 或 rollback；不得 fallback 到 Spot/IBKR。

## 20. 人工联系人和决策记录模板

不在仓库写私人 token/secret：

```yaml
gate: A | B | C | D | E | F | ROLLBACK
decision: APPROVED_TO_PROCEED | HOLD | ROLLBACK
reviewer: <name-or-id>
reviewedAtUtc: <UTC>
artifactDigest: <sha256>
executionTargetId: okx-perpetual-demo-paper-1
accountAlias: <non-secret alias>
instrumentId: <instrument-or-null>
maxNotionalUsdt: <decimal-or-null>
evidencePaths: []
constraints: []
comments: <text>
```
