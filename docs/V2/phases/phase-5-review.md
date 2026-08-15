# Phase 5：Crypto Perpetual Paper 审核记录

## 1. 当前状态

```yaml
phase: 5
status: IMPLEMENTED_AWAITING_REVIEW
decision: APPROVED
implementationReview: PENDING
reviewer: workspace-user
reviewedAtUtc: 2026-08-15T09:59:39Z
approvedDesignCommit: 556fb3da684b6e07acac489fbee28f770c8497aa
approvedRunbookCommit: 556fb3da684b6e07acac489fbee28f770c8497aa
constraints:
  - Paper/Demo only; Live remains disabled.
  - Online credentials, schema application, deployment, account mode/leverage settings,
    and order mutations require the separate runbook gate approvals.
exceptions:
  - id: PHASE4_GATE_F_NETWORK_WAIVER
    status: APPROVED
    approvedBy: workspace-user
    approvedAtUtc: 2026-08-15T09:59:39Z
    recordedAtUtc: 2026-08-15T09:35:12Z
    approvalSource: explicit-user-instruction
    scope: Allow Phase 5 to begin despite the latest Phase 4 Gate F network-related soak failures.
    limits:
      - Phase 4 FAIL evidence and review status remain unchanged.
      - The waiver does not count as a Phase 4 soak PASS.
      - Phase 5 must execute its own gates, failure drills, and 72-hour soak without inheriting this waiver.
implementationCompletedAtUtc: 2026-08-15T13:19:16Z
implementationCommits:
  main: 793c8fd4
  adapters: 5e49933b3ca9595af5332d4d6e1fcbe5b4ebc57b
  sharedSdk: c77ca77c7faf6c82d57cce72a5f09ebb55706234
  frontend: be4a3b3d6e7f397a22bf54d6de8c819ef4cc3830
implementationHardeningCompletedAtUtc: 2026-08-15T14:00:20Z
implementationHardeningCommits:
  main: b657fcc12e582cb89ff42e838ee8b56ea8cfbff7
  adapters: 6b89a5502e1f32189df8621a7f51b04cf8ae6297
offlineDevelopmentCompletedAtUtc: 2026-08-15T15:32:01Z
offlineDevelopmentCommits:
  main: 09519f37181154a19a1c3f54d0baf0c516b99bf1
  adapters: b2e745e189822fdc87dd65b0a666287bd75e9225
  sharedSdk: 5e8500969d92d0ae449595c620a412401e03427e
  frontend: 91cb8c619d05223fee4e4f66a095dd89b3d8e2c4
runtimeMutationsPerformed: false
```

在本文件完整记录 `decision: APPROVED`、reviewer、UTC 时间、批准 commit/hash 和限制条件前：

- 不得把 Phase 5 改为 `IN_PROGRESS`。
- 不得修改生产代码、数据库或配置。
- 不得安装/部署 Perpetual Adapter 或新 Runner。
- 不得连接 OKX Demo private API。
- 不得设置账户 position mode、margin mode 或 leverage。
- 不得提交任何 Demo/Production order。

## 2. 提交审核的材料

- [Phase 5 设计方案](phase-5-design.md)
- [Phase 5 部署与运行 Runbook](phase-5-runbook.md)
- 总体方案：`docs/V2/multi_asset_trading_infrastructure_final_plan.md`

设计基线：

```yaml
mainCommit: bac48b99577754ef230bc9d41fad68b4ccc8ea23
adapterCommit: 2415f68e4419224c7970b680c7ecec95ab630cb9
sharedSdkCommit: 2b99716ed124bd956edd15635108d5f6791b77ce
frontendCommit: 3c2f54b8d1a671d30b90988ce10e485d558be52f
designBranch: codex/phase-5-crypto-perpetual-paper-design
workspaceStatusAtAssessment: clean
```

Phase 4 最新 evidence（只记录，不改写）：

```yaml
phase4SoakDecision: FAIL
phase4SoakCompletedAtUtc: 2026-08-15T02:34:03.821267Z
phase4SoakDurationSeconds: 117016.369
phase4SoakFailure: maximum continuous soak outage exceeded
phase4StreamDecision: FAIL
phase4StreamCompletedAtUtc: 2026-08-15T02:30:06.177176Z
phase4StreamDurationSeconds: 77008.502
phase4StreamFailure: maximum continuous gap exceeded for ETH/USDT:ticker
phase4WaiverSource: explicit-user-instruction
```

## 3. 需要审核人逐项确认

请把每项填写为 `APPROVED`、`REJECTED` 或明确限制：

| # | 审核项 | 结论/限制 |
| --- | --- | --- |
| 1 | 接受 Phase 4 Gate F 网络失败准入例外，但保留原 FAIL evidence/status | APPROVED（用户明确指令，2026-08-15） |
| 2 | 仅 OKX Demo；Production/Live 和非 OKX exchange 永久禁用 | APPROVED |
| 3 | 仅 BTC/USDT、ETH/USDT USDT-settled linear perpetual | APPROVED |
| 4 | 单一 `ccxt_crypto` adapter/Runner profile；Spot/Perpetual 内部 target、reconciliation、cache、cursor 和 risk state 严格隔离 | APPROVED（用户范围澄清，2026-08-15；覆盖原独立 adapter/Runner 结论） |
| 5 | 固定 one-way/net、isolated、2x leverage；不自动调杠杆 | APPROVED |
| 6 | V2 `quantityDecimal` 固定表示合约张数，以 contractMultiplier 计算 base exposure/notional | APPROVED |
| 7 | mark/index/funding risk-increasing freshness 固定 5s/10s/60s available age | APPROVED |
| 8 | liquidation distance <=20% 或 mode/data/reconciliation 异常时仅允许经验证的 reduce-only | APPROVED |
| 9 | funding ledger 以 broker actual 为权威，本地 expected 仅做 reconciliation diff | APPROVED |
| 10 | 开发顺序和 Gate A–F 按 runbook 串行，online mutation 分级另行人工确认 | APPROVED |
| 11 | Phase 5 完成需连续 72 小时 soak 且跨至少 6 个实际 funding boundary | APPROVED |
| 12 | 本次设计批准不自动授权凭据、schema、部署、mode/leverage mutation 或 order mutation | APPROVED |

## 4. 审核意见

```yaml
reviewerComments: "用户明确同意设计并要求开始开发；本次授权仅覆盖离线代码开发与测试。"
requiredChanges: []
approvedExceptions:
  - PHASE4_GATE_F_NETWORK_WAIVER
securityConstraints:
  - OKX Demo/Paper only; no Production credentials or endpoints.
  - Secrets remain confined to the unified `ccxt_crypto` Runner boundary.
canaryConstraints:
  - Every online gate requires a separate explicit approval under the runbook.
```

## 5. 实现审核证据

```yaml
offlineValidation:
  mainTargetedPytest: "PASS — 84 passed, 1 conditionally skipped"
  adapterPytest: "PASS — 68 tests (Spot/unified entrypoint 48 + internal Perpetual context 20; run separately)"
  sharedSdkPytest: "PASS — 360 tests"
  frontendTypecheck: PASS
  frontendBrokerRuntimeTests: "PASS — brokerRuntimeApi, brokerRuntimeEvents, brokerRuntimeSlice, BrokerAdapterSelector"
  frontendChangedFilesLint: PASS
  frontendAccountSummaryComponentTest: PASS
hardeningValidation:
  unifiedAdapterLifecycleAndContracts: "PASS — Spot/unified entrypoint 48 + internal Perpetual context 20 tests"
  cryptoRunnerRiskAndMarketDataTargeted: "PASS — included in the 84-test Phase 5 suite"
  brokerRunnerOrdersMarketRiskValidationRegression: "559 passed, 7 environment/unrelated failures; both socket-sandbox failures passed when rerun with local socket permission"
  pythonCompileAll: PASS
  diffCheck: PASS
knownValidationLimits:
  - "完整 frontend test runner 被仓库缺失 tests/test-environment.mjs 阻断；相关变更测试已单独通过。"
  - "完整 frontend lint 仍有 src/store/thunks/strategies.ts 的 6 个既有 unused-variable 错误；本次变更文件 lint 通过。"
  - "tests/broker_runner/test_projectx_topstep_adapter.py::test_dry_run_halts_after_realtime_equity_reaches_mll 单独复跑仍失败：期望 ruleId=account.maximum_loss_limit，实际为 equity_floor.trailing_eod_balance；该文件及逻辑未被 Phase 5 变更修改。"
  - "两个 ProjectX 收集失败来自 Python 3.13 环境中的 trio 构造兼容问题；与 Phase 5 文件无交集。"
  - "两个 MES 时间相关测试在周六运行时因市场关闭而失败；与 Phase 5 文件无交集。"
  - "本地 Redis/MariaDB 容器未向宿主机发布端口，因此未执行需要宿主机直连的数据库集成用例；未为测试擅自变更部署。"
  - "当前环境未安装 ruff；已用 compileall、diff check、pytest 和变更文件 eslint 覆盖离线检查。"
onlineValidation: NOT_RUN
schemaApplied: false
deploymentPerformed: false
brokerConnectionPerformed: false
orderMutationPerformed: false
```

## 6. 批准模板

批准时更新为：

```yaml
phase: 5
status: APPROVED
decision: APPROVED
reviewer: <name-or-id>
reviewedAtUtc: <YYYY-MM-DDTHH:MM:SSZ>
approvedDesignCommit: <git-commit>
approvedRunbookCommit: <git-commit>
constraints:
  - Paper/Demo only; Live remains disabled.
  - Online credentials, mode/leverage settings, deployment, and mutations require runbook gate approvals.
exceptions:
  - id: PHASE4_GATE_F_NETWORK_WAIVER
    status: APPROVED
    approvedBy: <name-or-id>
    approvedAtUtc: <UTC>
    limits:
      - Preserve Phase 4 FAIL evidence and do not treat it as a soak PASS.
      - Do not reuse the waiver for Phase 5 validation.
```

如果任何核心语义需要修改，保持 `UNDER_REVIEW/PENDING`，先修订 design/runbook 并提交新的审核 commit。不得批准旧 hash 后继续修改 quantity unit、margin/mode、leverage、freshness、liquidation、funding、topology 或 gate 语义。

## 7. 开发后验收记录

设计批准时不填写：

```yaml
implementationCommit: 09519f37181154a19a1c3f54d0baf0c516b99bf1
adapterImplementationCommit: b2e745e189822fdc87dd65b0a666287bd75e9225
sharedSdkImplementationCommit: 5e8500969d92d0ae449595c620a412401e03427e
frontendImplementationCommit: 91cb8c619d05223fee4e4f66a095dd89b3d8e2c4
runtimeImageDigest: null
ccxtVersion: null
ccxtWheelSha256: null
offlineTests: PASS
legacyRegression: PARTIAL_ENVIRONMENT_LIMITED
publicReadOnlyGate: null
privateReadOnlyGate: null
modeLeverageGate: null
reduceOnlyCertification: null
paperCanaryGate: null
fundingBoundaryGate: null
seventyTwoHourSoak: null
faultDrills: null
secretScan: null
reconciliationResult: null
finalDecision: PENDING
```
