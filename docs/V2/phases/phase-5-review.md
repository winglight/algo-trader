# Phase 5：Crypto Perpetual Paper 审核记录

## 1. 当前状态

```yaml
phase: 5
status: GATE_F_RUNNING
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
  - id: PHASE5_READ_ONLY_NETWORK_CONTINUITY_WAIVER
    status: APPROVED
    approvedBy: workspace-user
    approvedAtUtc: 2026-08-16T01:52:04Z
    approvalSource: explicit-user-instruction-continue-after-gate-a-failure-review
    scope: Allow non-order Gate B readback and Gate D offline certification to continue after Gate A network continuity failure.
    limits:
      - Gate A and Gate B FAIL evidence and status remain unchanged.
      - Point-in-time private readback does not count as a four-hour Gate B PASS.
      - This waiver does not authorize schema changes, deployment binding, Demo order/cancel mutations, funding position canary, or soak.
  - id: PHASE5_EXPEDITED_A_E_REVALIDATION
    status: APPROVED
    approvedBy: workspace-user
    approvedAtUtc: 2026-08-20T04:42:00Z
    approvalSource: explicit-user-instruction
    scope: After the target-recovery remediation, perform a rapid A-E regression and prioritize a fresh formal Gate F instead of repeating both four-hour A/B windows.
    limits:
      - The shortened A/B observations are recorded as RAPID_PASS, not formal four-hour Gate PASS.
      - Previous PASS/FAIL evidence remains unchanged and is not rewritten.
      - Gate C is readback-only; Gate E reuses the approved canary and performs no new order mutation.
      - Gate F still requires 72 continuous hours and at least six actual funding boundaries from its new zero point.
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
runtimeMutationsPerformed: true
onlineValidationStartedAtUtc: 2026-08-16T00:38:00Z
onlineValidationStoppedAtUtc: null
onlineValidationResumedAtUtc: 2026-08-16T15:27:28Z
onlineValidationDecision: GATE_F_RUNNING
onlineValidationStopReason: The 2026-08-16 Gate A public-stream and Gate F failures remain FAIL evidence. After target-scoped recovery remediation, the user approved rapid A-E revalidation instead of repeating the complete A/B duration gates. Rapid A-E passed with no new mutation. The 2026-08-20T04:45:06Z recorder stopped without a terminal summary after its Runner generation changed and is INVALIDATED_NOT_COUNTED; a replacement formal flat Gate F started from zero at 2026-08-20T06:44:39Z.
postGateEHardeningCompletedAtUtc: 2026-08-16T10:19:31Z
postGateEHardeningCommits:
  main: 2b564215e268a0a264c15e2aa6c45ef0876e9a85
  adapters: 9db6058
  frontend: 78b5f3f591d27038e4a5ea7ff7cebdaa0c107220
gateFHardeningCommits:
  main: [27edfa01, 4ddbd04c, 06a3dfe8]
  adapters: [3499661, af6d440, 71601bc, 8a8a365, a80276c]
riskRuntimeHardeningCommits:
  main: [75467868, eaaa967e, ef2daed7, 8128fd01, dbfdd8e1]
multiAccountUiCommits:
  main: [c876f076, 34b34ab5, a14076f9, 05435134, 844fe959, e6adc125, 9b03651d, 3d234cd0, 9163efa7]
  adapters: b1eae09
  frontend: [ab4b2f4, cef692b, 0dc6ea7, df96392, 65dbf36, d5c84a8, 25fe488, a20a92f]
flatPositionNormalizationCommit:
  adapters: 592c4e2
frontendRegressionCommit: 01da851
faultDrillContractHardening:
  completedAtUtc: 2026-08-16T20:42:37Z
  mainCommit: 2dac6dbf
  schemaVersion: phase5-fault-drill-summary.v2
  offlineValidation: PASS_64_TESTS
  onlineExecution: PENDING_SEPARATE_APPROVAL
  runtimeMutationPerformed: false
faultBoundaryHardening:
  completedAtUtc: 2026-08-16T20:52:05Z
  mainCommit: b20330d8
  adaptersCommit: 31fd806
  offlineValidation: "PASS — Orders/global-risk 27; focused Orders 8; Market Data/Risk 6; Perpetual adapter 42; Ruff PASS"
  deployedServices: [market-data, orders]
  deploymentMethod: service-watchdog
  deploymentHealth: PASS
  brokerRunnerRestarted: false
  onlineFaultInjectionPerformed: false
gateFailureRootCauseHardening:
  completedAtUtc: 2026-08-20T04:36:07Z
  mainCommits: [6d803583, ef6cc69c, 6ce7a1ca]
  adaptersCommit: 40cf822
  sharedSdkCommit: 8d8857c
  rootCause: Spot readiness recovery was evaluated before routing a Perpetual reconciliation read, and one failed mark/index REST heartbeat discarded successful sibling refreshes. This amplified an OKX timeout into target-scoped 503 and stale-cache failures.
  remediation: Perpetual cached reconciliation is routed before Spot readiness, fresh cached reads remain available during private-stream recovery, and heartbeat results are applied independently per instrument/object while mutations remain fail-closed.
  regression: "PASS — unified adapter 21; Perpetual adapter 44; Market Data 51; Strategy Spec 43; Shared SDK 8; topology 7; Ruff PASS"
  deployment: "Broker Runner recreated while restoring the missing service-watchdog control plane; Market Data and Strategy Spec restarted through watchdog HTTP actions"
  preflight: "PASS — 10/10 Gate B-shape read-only samples, zero errors, generation=1, max ages mark 0.592s/index 1.478s/funding 20.148s"
  expeditedValidation:
    decision: EXPEDITED_PASS_WITH_USER_WAIVER
    evidence: logs/phase5/phase5-a-e-rapid-20260820T044316Z/summary.json
    formalGatePassClaimed: false
  invalidatedGateFRun:
    runId: phase5-gate-f-flat-soak-rerun2-20260820T044457Z
    disposition: INVALIDATED_NOT_COUNTED
    startedAtUtc: 2026-08-20T04:45:06.253862Z
    lastEventAtUtc: 2026-08-20T05:01:06.353245Z
    eventCount: 18
    reason: Recorder stopped without a terminal summary after the Runner generation changed; continuity cannot be proven.
  activeGateFRun: phase5-gate-f-flat-soak-rerun3-20260820T064500Z
  activeGateFStartedAtUtc: 2026-08-20T06:44:39.581666Z
mainIntegration:
  completedAtUtc: 2026-08-20T06:41:00Z
  mainCommit: 4757ee50c0f7a36d7dc7400ad0b66fa9c6ce2b4c
  adaptersCommit: 0f34a78d066bbb92ed1b21ce20d8ce21667d686f
  sharedSdkCommit: db6471668cff2d61c9eecec5f6198937d0d8c71d
  frontendCommit: dffc2d2db0e2afac3673ede0f329513c4c6defb0
  validation: "PASS — main targeted 132; adapters 77; shared SDK targeted 17; frontend typecheck and 74 compiled test files; Compose config"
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
  frontendMultiAccountPanelTest: PASS
  frontendProductionBuild: PASS
  frontendFullTestRunner: "PASS — 72 compiled test files"
  frontendLint: PASS
  adapterMultiAccountCapabilityContract: "PASS — 50 tests"
hardeningValidation:
  unifiedAdapterLifecycleAndContracts: "PASS — Spot/unified entrypoint 51 + internal Perpetual context 39 tests"
  cryptoRunnerRiskAndMarketDataTargeted: "PASS — included in the 84-test Phase 5 suite"
  brokerRunnerOrdersMarketRiskValidationRegression: "559 passed, 7 environment/unrelated failures; both socket-sandbox failures passed when rerun with local socket permission"
  pythonCompileAll: PASS
  diffCheck: PASS
knownValidationLimits:
  - "tests/broker_runner/test_projectx_topstep_adapter.py::test_dry_run_halts_after_realtime_equity_reaches_mll 单独复跑仍失败：期望 ruleId=account.maximum_loss_limit，实际为 equity_floor.trailing_eod_balance；该文件及逻辑未被 Phase 5 变更修改。"
  - "两个 ProjectX 收集失败来自 Python 3.13 环境中的 trio 构造兼容问题；与 Phase 5 文件无交集。"
  - "两个 MES 时间相关测试在周六运行时因市场关闭而失败；与 Phase 5 文件无交集。"
  - "本地 Redis/MariaDB 容器未向宿主机发布端口，因此未执行需要宿主机直连的数据库集成用例；未为测试擅自变更部署。"
  - "当前环境未安装 ruff；已用 compileall、diff check、pytest 和变更文件 eslint 覆盖离线检查。"
onlineValidation: "Gate C/D/E PASS; original Gate A/B continuity FAIL retained; independent Gate A rerun and formal Gate F 72-hour soak RUNNING; schema PASS"
schemaApplied: true
deploymentPerformed: true
brokerConnectionPerformed: true
orderMutationPerformed: true
omsOrderRecordsCreated: 8
```

线上验证严格限定为 OKX Demo/Paper，Live 始终禁用。已按用户批准完成数据库备份与 additive schema migration，并执行 Gate E 限额内的 Demo 下单/撤单；未绑定或启用任何 Live 交易 deployment。

Gate C 因启动时 fail-closed policy readback 是 Gate A 只读上下文进入 `trading_ready` 的前置条件，实际在 Gate A 前执行。本次 runbook 已明确该依赖发生时采用 `C -> A -> B`；后续也可把 Gate A readiness 从私有账户 policy 解耦。本次不把顺序偏差隐藏为 Gate A PASS。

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
implementationCommit: f800f8b9f20debbe99603ae946148b2888d264d2
adapterImplementationCommit: 3ad76f2ba6b0b0d2bfeaa77b4fb086266aa4db8d
sharedSdkImplementationCommit: 5e8500969d92d0ae449595c620a412401e03427e
frontendImplementationCommit: 91cb8c619d05223fee4e4f66a095dd89b3d8e2c4
runtimeImageDigest: sha256:be8c2a8e47fa9f41e63a5cff432a8afa1fa72af41f31484601dcf039c36ddcdc
runtimeImageManifestSha256: sha256:be8c2a8e47fa9f41e63a5cff432a8afa1fa72af41f31484601dcf039c36ddcdc
runtimeStartedAtUtc: 2026-08-16T18:53:33.953848Z
ccxtVersion: 4.5.56
ccxtWheelSha256: null
adapterWheelSha256: 460753cb75dd1c4c3601447b523cba81ad772c0775886f2ac52363dd18d25853
perpetualInternalWheelSha256: b188d1a3d86730c7ccfa54fa409a2b27a6eaae32c6b872cb1d656985fdc9c1c2
offlineTests: PASS
legacyRegression: PARTIAL_ENVIRONMENT_LIMITED
publicReadOnlyGate:
  decision: FAIL
  stream:
    runId: phase5-gate-a-stream-20260816T0117Z
    durationSeconds: 45.378
    completedAtUtc: 2026-08-16T01:18:13.151219Z
    failure: "market-data liveness threshold exceeded: crypto-perpetual:BTC-USDT:USDT:OKX:mark"
    evidence: logs/phase5/phase5-gate-a-stream-20260816T0117Z/summary.json
  rest:
    runId: phase5-gate-a-rest-20260816T0117Z
    durationSeconds: 180.04
    failure: "stale mark data; paired stream failed; window terminated without continuation"
    evidence: logs/phase5/phase5-gate-a-rest-20260816T0117Z/summary.json
  logAudit:
    decision: PASS
    lines: 6
    orderMutations: 0
    secretOrSignedMaterialMatches: 0
    targetDrift: 0
    evidence: logs/phase5/phase5-gate-a-log-audit-20260816T0117Z.json
privateReadOnlyGate:
  decision: FAIL
  runId: phase5-gate-b-20260816T0133Z
  startedAtUtc: 2026-08-16T01:46:46.192748Z
  completedAtUtc: 2026-08-16T01:49:16.270493Z
  durationSeconds: 150.076
  samples: 0
  transientFailures: 3
  maxConsecutiveFailures: 3
  failure: "maximum continuous gate outage exceeded while reconciliation requests timed out"
  evidence: logs/phase5/phase5-gate-b-20260816T0133Z/summary.json
  logAudit:
    decision: PASS
    lines: 5
    orderMutations: 0
    secretOrSignedMaterialMatches: 0
    targetDrift: 0
    evidence: logs/phase5/phase5-gate-b-log-audit-20260816T0133Z.json
  pointInTimeReadback:
    decision: PASS_POINT_IN_TIME_ONLY
    completedAtUtc: 2026-08-16T01:52:04Z
    orderUpdates: 0
    fills: 0
    positions: 0
    nonFlatPositionRiskRows: 0
    fundingLedgerRows: 0
    evidence: logs/phase5/phase5-gate-b-point-readback-20260816T0152Z/summary.json
modeLeverageGate:
  decision: PASS
  completedAtUtc: 2026-08-16T00:39:51.013411Z
  approvalId: user-20260816-online-validation
  preconditions:
    nonFlatPositions: 0
    openOrders: 0
  mutations:
    - "BTC/USDT:USDT leverage 3 -> 2"
    - "ETH/USDT:USDT leverage 3 -> 2"
  readback: "ONE_WAY / ISOLATED / 2x exact match for both symbols"
  evidence: logs/phase5/phase5-gate-c-apply-20260816T0040Z/summary.json
  finalReadOnlyCheck:
    decision: PASS
    completedAtUtc: 2026-08-16T01:31:14.156744Z
    nonFlatPositions: 0
    openOrders: 0
    mutations: 0
    evidence: logs/phase5/phase5-gate-c-final-readback-20260816T0125Z/summary.json
reduceOnlyCertification:
  decision: PASS
  completedAtUtc: 2026-08-16T01:49:10Z
  adapterCommit: 3ad76f2ba6b0b0d2bfeaa77b4fb086266aa4db8d
  scenarios: "long/short partial/full close; reject cross-zero/wrong-side; stale entry blocked; strict reduce-only allowed"
  tests: "Perpetual adapter 25 passed; unified Spot 48 passed; main risk/routing/simulation 8 passed"
  onlineOrderMutations: 0
  evidence: logs/phase5/phase5-gate-d-offline-20260816T0149Z/summary.json
paperCanaryGate:
  decision: PASS_WITH_FAIL_CLOSED_RECOVERY
  approvedBy: workspace-user
  approvedAtUtc: 2026-08-16T05:31:54Z
  approvalSource: explicit-user-instruction
  proposedInstrumentId: crypto-perpetual:BTC-USDT:USDT:OKX
  proposedMaximumNotionalUsdt: "10"
  minimumQuantityContractsDecimal: "0.01"
  minimumNotionalAtSnapshotUsdt: "6.3021"
  markPriceDecimal: "63021"
  markAvailableAtUtc: 2026-08-16T01:55:30.123000Z
  constraints: "one account, one deployment, one instrument, one open order; first zero-fill limit submit/cancel, then minimum round trip and reduce-only flat"
  schemaPrecheck:
    decision: PASS
    backupSha256: 02832978415ff9510720059c8a4b6ade6c41a03f3574a2389d9ca85ef1df000a
    migrationSha256: 5c4cbc0868c21a894d95ba86fd69f17c88c1ac9ff8e7939cc7f6999847ade559
    addedOrderColumns: "execution_policy_id, reduce_only, margin_mode, leverage_decimal"
    fundingLedgerTableExists: true
    duplicateFundingKeys: 0
    invalidPerpetualRows: 0
    requiredMigration: src/orders/migrations/20260815_100000_phase5_perpetual_paper.sql
    evidence: logs/phase5/phase5-schema-gate-20260816T0535Z/summary.json
  execution:
    zeroFillSubmitCancel: PASS
    zeroFillOmsOrderId: 24
    zeroFillBrokerOrderId: "3837728281102204928"
    zeroFillFinalStatus: Cancelled
    minimumRoundTrip: PASS
    openOmsOrderId: 25
    openBrokerOrderId: "3837730311044677632"
    openFillId: "4332912183"
    openFillPriceDecimal: "62970.3"
    reduceOnlyClose: PASS_FAIL_CLOSED_RECOVERY
    closeClientOrderId: p5enativeclose1
    closeBrokerOrderId: "3837742979285598208"
    closeFillId: "4332921115"
    closeFillPriceDecimal: "62983.3"
    closeRecoveryReason: "Runner reconciliation entered fail-closed after repeated OKX network timeouts; the approved Demo adapter native path submitted one reduce-only close and unified reconciliation subsequently ingested it."
    brokerMutations: 4
    omsRejectedRecords: [18, 19, 20, 21, 22]
    failure: null
    accountModeGate:
      accountLevel: "2"
      positionMode: net_mode
      spotState: trading_ready
      perpetualState: trading_ready
      policyMatches: true
    finalOpenOrders: 0
    finalFills: 2
    finalNonFlatPositions: 0
    finalPositionRiskRows: 0
    finalMarginUsedDecimal: "0"
    logAudit: PASS_NO_INTERNAL_500
    evidence: logs/phase5/phase5-gate-e-20260816T1030Z/summary.json
  proposalEvidence: logs/phase5/phase5-gate-e-proposal-20260816T0155Z/summary.json
  evidence: logs/phase5/phase5-gate-e-20260816T1030Z/summary.json
fundingBoundaryGate:
  decision: HOLD_AWAITING_SEPARATE_APPROVAL_AND_FLAT_SOAK_COMPLETION
  mutationPerformed: false
  instrumentId: crypto-perpetual:BTC-USDT:USDT:OKX
  quantityContractsProposal: "0.01"
  observedMarkPriceDecimal: "63070.1"
  estimatedNotionalDecimal: "6.30701"
  maximumNotionalProposalDecimal: "10"
  observedFundingRateDecimal: "0.0001"
  estimatedAbsoluteFundingDecimal: "0.000630701"
  executionWindow: FIRST_ACTUAL_FUNDING_BOUNDARY_AFTER_GATE_F_PASS
  holdReason: "The active formal Gate F run is flat; opening a canary position now would invalidate its accumulated window. A fresh, separate approval is also still required at execution time."
  proposalEvidence: logs/phase5/phase5-funding-boundary-proposal-20260816T2032Z.json
readOnlyGateReruns:
  gateA:
    decision: RUNNING
    startedAtUtc: 2026-08-16T20:15:32Z
    durationSecondsRequired: 14400
    mutationExpected: false
    restRunId: phase5-gate-a-rest-rerun-20260816T2015Z
    streamRunId: phase5-gate-a-stream-rerun-20260816T2015Z
    latestCheckpoint:
      observedAtUtc: 2026-08-16T20:30:33Z
      restSuccessfulSamples: 16
      restFailedSamples: 0
      streamProgressSamples: 15
      streamObjectTypesCovered: 6
      maximumMarkGapSeconds: 1.027
      maximumIndexGapSeconds: 2.123
      maximumFundingGapSeconds: 21.825
      metadataHashSets: 1
    restEvidence: logs/phase5/phase5-gate-a-rest-rerun-20260816T2015Z/evidence.jsonl
    streamEvidence: logs/phase5/phase5-gate-a-stream-rerun-20260816T2015Z/evidence.jsonl
  gateB:
    decision: PENDING_GATE_A_PASS
seventyTwoHourSoak:
  decision: RUNNING
  runId: phase5-gate-f-flat-soak-20260816T1854Z
  startedAtUtc: 2026-08-16T18:55:06Z
  durationSecondsRequired: 259200
  minimumFundingBoundariesRequired: 6
  mutationExpected: false
  positionMode: FLAT
  outageThresholdSeconds: 120
  reconciliationStallThresholdSeconds: 180
  latestCheckpoint:
    observedAtUtc: 2026-08-16T20:30:06Z
    actualFundingBoundariesCrossed: 0
    successfulSamples: 96
    failedSamples: 0
    maximumConsecutiveFailedSamples: 0
    maximumConsecutiveOutageSeconds: 0
    accountStateHashStable: true
    metadataHashesStable: true
    fundingScheduleAdvancedToUtc: 2026-08-17T00:00:00Z
    nonFlatPositions: 0
    fundingLedgerEntries: 0
    reconciliationGeneration: 88
    maximumMarkAgeSeconds: 4.039
    maximumIndexAgeSeconds: 4.234
    maximumFundingAgeSeconds: 51.294
    decision: PASS_CONTINUE
  checkpointLogAudit:
    observedThroughUtc: 2026-08-16T20:30:00Z
    decision: PASS
    lines: 2583
    exactSecretMatches: 0
    mutations: 0
    targetDrift: 0
    anomalyEvents: 0
    evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1854Z/checkpoint-log-audit-20260816T2030Z.json
  invalidatedRuns:
    - runId: phase5-gate-f-flat-soak-20260816T1242Z
      decision: INVALIDATED_NOT_COUNTED
      reason: validator sampled during an in-progress bounded reconciliation
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1242Z/evidence.jsonl
    - runId: phase5-gate-f-flat-soak-20260816T1249Z
      decision: INVALIDATED_NOT_COUNTED
      reason: pre-hardening runtime entered blocked state
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1249Z/evidence.jsonl
    - runId: phase5-gate-f-flat-soak-20260816T1329Z
      decision: INVALIDATED_NOT_COUNTED
      startedAtUtc: 2026-08-16T13:31:08Z
      lastSampleAtUtc: 2026-08-16T13:50:08Z
      reason: recorder and temporary Runner execution sessions exited 137; subsequent persistent Runner was explicitly stopped by service-watchdog as unlicensed
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1329Z/evidence.jsonl
    - runId: phase5-gate-f-flat-soak-20260816T1457Z
      decision: INVALIDATED_NOT_COUNTED
      startedAtUtc: 2026-08-16T14:57:33Z
      lastSampleAtUtc: 2026-08-16T15:22:33Z
      reason: Broker Runner was recreated while deploying the multi-account summary isolation fix; continuity was intentionally reset
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1457Z/evidence.jsonl
    - runId: phase5-gate-f-flat-soak-20260816T1526Z
      decision: INVALIDATED_NOT_COUNTED
      startedAtUtc: 2026-08-16T15:27:28Z
      completedAtUtc: 2026-08-16T16:10:29Z
      successfulSamples: 34
      transientFailures: 10
      maximumConsecutiveFailedSamples: 3
      actualFundingBoundariesCrossed: 1
      reason: OKX alternated between an omitted closed position and an equivalent zero-contract position row; the raw reconciliation hash treated those two flat representations as drift and correctly terminated the recorder after three failed samples. Adapter commit 592c4e2 now canonicalizes both representations to an empty position set.
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1526Z/summary.json
    - runId: phase5-gate-f-flat-soak-20260816T1628Z
      decision: INVALIDATED_NOT_COUNTED
      startedAtUtc: 2026-08-16T16:31:42Z
      lastSampleAtUtc: 2026-08-16T18:02:43Z
      successfulSamples: 91
      reason: A remote websocket close exposed zero-delay reconnect loops in both unified adapter contexts. The loops emitted more than 90,000 retry records in about 75 seconds, starved Perpetual REST reconciliation into HTTP 503, and the recorder process did not survive. Adapter commit 8a8a365 applies bounded 1/2/4/.../30-second reconnect backoff to Spot and Perpetual streams; the Runner was rebuilt before the next run.
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1628Z/evidence.jsonl
    - runId: phase5-gate-f-flat-soak-20260816T1844Z
      decision: INVALIDATED_NOT_COUNTED
      startedAtUtc: 2026-08-16T18:45:09Z
      lastSampleAtUtc: 2026-08-16T18:50:09Z
      successfulSamples: 4
      transientFailures: 2
      reason: The five-second mark freshness contract still depended on change-driven websocket delivery, producing alternating stale-mark samples while the adapter remained connected. Adapter commit a80276c adds an on-demand REST heartbeat when mark/index cache age reaches two seconds without weakening the five-second fail-closed threshold. The Runner was rebuilt before the next run.
      evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1844Z/evidence.jsonl
  runtimeLicenseBlock:
    observedAtUtc: 2026-08-16T14:39:48Z
    licenseState: expired_hard
    onboardingReason: membership_expired
    watchdogEvidence: "stopped unlicensed container for service=broker-runner at 2026-08-16T14:38:06Z and 2026-08-16T14:39:08Z"
    resolution: renew or link an active Cloud membership, then revalidate through the supported license flow
    resolvedAtUtc: 2026-08-16T14:45:00Z
    resolvedState: active
  latestFormalRun:
    runId: phase5-gate-f-flat-soak-20260816T1854Z
    decision: FAIL
    startedAtUtc: 2026-08-16T18:55:06.515636Z
    completedAtUtc: 2026-08-17T11:57:08.738310Z
    durationSeconds: 61322.312
    successfulSamples: 988
    transientFailures: 35
    maximumConsecutiveFailedSamples: 3
    actualFundingBoundariesCrossed: 2
    requiredFundingBoundaries: 6
    failure: maximum continuous soak outage exceeded
    evidence: logs/phase5/phase5-gate-f-flat-soak-20260816T1854Z/summary.json
  expeditedGateAEvidence:
    rest: logs/phase5/phase5-gate-a-rest-rerun2-20260820T043557Z/evidence.jsonl
    publicStream: logs/phase5/phase5-gate-a-stream-rerun2-20260820T043557Z/evidence.jsonl
    disposition: STOPPED_BY_USER_EXPEDITED_VALIDATION_NOT_COUNTED_AS_FORMAL_PASS
  activeGateFEvidence: logs/phase5/phase5-gate-f-flat-soak-rerun3-20260820T064500Z/evidence.jsonl
faultDrills:
  decision: PENDING_ONLINE_EXECUTION
  evidenceContract: phase5-fault-drill-summary.v2
  contractCommit: 2dac6dbf
  latestOfflineRegression: "PASS — validation suite 64 tests; validator-specific suite 10 tests; Ruff and compileall PASS"
  runtimeBoundaryRegression: "PASS — Redis/DB fail closed, target rejection alert, funding sequence/missing, liquidation boundary, clock skew, generation recovery"
  onlineMutationPerformedForDrills: false
secretScan: "PASS for Gate A bounded window"
reconciliationResult: "Gate E final target reconciliation: open orders=0, fills=2, non-flat positions=0, position risk=0, margin used=0"
finalDecision: GATE_F_RUNNING
```

运行期硬化修复包含：按 broker 实际小数合约步长量化、外部浮点边界 Decimal 规范化、OKX index instrument 映射、毫秒字符串时间戳解析、有界只读恢复、市场发现范围收窄，以及统一 Adapter 内部 Perpetual stream failure 诊断暴露。Spot 与 Perpetual 仍由同一个 `ccxt_crypto` Adapter/Runner 提供，最终诊断同时包含 `CRYPTO_SPOT` 和 `CRYPTO_PERPETUAL` 两个内部 context。

Gate A 失败后连接自动恢复；用户批准继续非订单验证后，Gate B 正式窗口也因连续 reconciliation timeout 而 FAIL，但随后 90 秒上限的单次私有 readback 成功，仍为空仓、零订单/成交、零 funding ledger；该快照不替代四小时 PASS。Gate D 离线认证 PASS。Gate E 的 schema gate 已完成备份、additive migration、约束验证和 Orders watchdog 重启。

后续硬化修复消除了 Runner 500、重复 WebSocket teardown、未回收 Future、Spot clock-skew 误判和 funding silent-stream 重置，并保持同一 `ccxt_crypto` Adapter 内部连接隔离。Gate F 期间继续发现并修复三类内部放大源：每 60 秒重复执行全量 policy/metadata readback、首次 Perpetual reconciliation 失败后不恢复、以及 balance/position WebSocket burst 对每个事件都触发 REST reconciliation。当前实现把全量验证降到 900 秒、轻量 reconciliation 保持 60 秒，为 Perpetual 增加单飞指数退避启动恢复，并把 WebSocket reconciliation 合并为每个间隔最多一次 provider fanout。

前端资产选择与订单提交现以 `CRYPTO_SPOT` / `CRYPTO_PERPETUAL` 明确区分，显示 `现货` / `永续`，不拆分 adapter。账户概览改为显式 Spot/Perpetual 标签，账户选择单向联动持仓账户；持仓面板可独立浏览 Spot/Perpetual，避免反向切换账户上下文。订单卡片、订单详情、策略面板及策略详情中的 Crypto 资产名均追加 Spot/Perpetual 后缀。标签仅在 adapter manifest 显式声明 `multi_account`、同时支持两个 Crypto asset class、并且实际发现一份 Spot 与一份 Perpetual 账户摘要时显示；两个同类型摘要不得启用标签。账户服务短暂不可用时原先会返回 `account=DEMO` 的降级快照，前端将其持久化并默认分类为 Spot，导致双 Spot 标签；main commit `3aaaf8f1` 改为空 identity，frontend commit `65dbf36` 增加实际类型组合门槛，adapter commit `8382b79` 为真实摘要增加明确 `AssetClass` 字段，从三层消除该伪账户路径。为处理修复部署前已打开页面内仍存活的旧 Redux 状态，frontend commit `d5c84a8` 在收到空降级摘要或任一真实账户摘要时主动淘汰历史 `DEMO` identity；最新前端静态构建已单独部署。后续完成性审计发现策略面板原先只凭 symbol 字符串推断产品类型，`BTC/USDT` 永续策略可能被误标为 Spot；frontend commit `25fe488` 将标准策略 parameters 和 SPEC subscription binding 中的 `sec_type` / `assetClass` 显式映射到展示 DTO，策略卡片、详情和 performance order 优先使用该身份；commit `a20a92f` 又确保实时 status 更新继承显式产品类型，不会在页面运行后退化。73 个编译前端测试文件、相关 realtime 集成测试、类型检查、lint 与生产构建通过。账户 summary 与 position 更新按每条记录的 account identity 拆分，订阅刷新主动发布 Spot/Perpetual 两份快照；线上冷启动验证显示 Spot 账户约 69,939.06 USD、Perpetual 账户约 4,999.93 USDT，Perpetual 持仓为空，账户切换单向联动持仓标签。

同一次 UI 核查还定位到 Spot 持仓 MARK PRICE 为空的部署根因：本机只有 Python 3.9，而 `run_local_compose.sh` 静默忽略 Python 3.11+ 配置生成失败，留下空的 Market Data service env；服务注册因此使用容器内不可达的 `127.0.0.1:8102`。Main commit `28910e98` 强制选择兼容解释器，并在宿主机没有 Python 3.11+ 时使用已构建 Backend image 生成配置，不再吞掉失败。重新生成配置并经 watchdog 依次重启 Market Data、Account 后，Market Data health 为 OK，Account 强制只读刷新返回 BTC/USDT mark `63205.2`、ETH/USDT mark `1887.11`，新 Account 实例不再出现 localhost 连接错误；Runner 与 Gate F recorder 未重启。

恢复服务发现后又确认 Account 的实时行情订阅数仍为 0：共用 market-hours helper 将 `CRYPTO_SPOT` / `CRYPTO_PERPETUAL` 落入工作日兜底逻辑，在 2026-08-16（周日）把 OKX 错判为休市并跳过订阅。Account 先增加 7×24 防御判定，但随后线上证据显示 Market Data 自己仍因同一共享规则暂停价格流，只每 5 秒重发 `observed_at` 不前移的旧缓存；“最近收到”不能替代源行情新鲜度。Shared SDK commit `1ab9957` 将 `CRYPTO` / `CRYPTO_SPOT` / `CRYPTO_PERPETUAL` 及已知 Crypto exchange 统一定义为 7×24，`is_market_open` 与 `next_market_open` 使用同一规则。14 项 Shared SDK Crypto/多资产/market-hours 回归通过；经 watchdog 仅重启 Market Data 后，BTC/USDT 与 ETH/USDT 的真实 `observed_at` 连续前移，线上 freshness 分别约 `0.159s` 与 `0.531s`，Account 持仓同步更新为 BTC `63174.8`、ETH `1885.97`。Runner 与 Gate F recorder 未重启。

多账户在线复查还发现 legacy Account REST cache 会被 Perpetual 余额事件替换外层 account identity，同时保留 Spot positions，形成“Perpetual envelope + Spot rows”的非原子快照。Main commit `008e0702` 将摘要、持仓与 ticker publish state 全部按 account identity 分区，固定 Spot 为当前 legacy REST primary，并为每个账户独立发布 summary、positions 与 pricing；33 项 Account 回归通过。Account watchdog 重启后的连续只读验证始终返回 `account=okx-demo` 且所有 position rows 同属 `okx-demo`，不再发生跨账户拼接；Perpetual 状态继续通过独立事件发布给前端标签页。

同一类按账户原子推送在 Risk 暴露了下游覆盖问题：Spot positions 后紧跟的空 Perpetual snapshot 会清空全局持仓缓存，使订阅目标在“2/0”之间反复切换并触发恢复放大；修复前 30 秒窗口共出现 50 次 `/market/subscription` 查询。Main commit `75467868` 将 Risk 持仓状态按 account identity 分区后再合并，空账户快照只清理本账户，并保留跨账户相同 symbol/contract 的独立 identity。commit `eaaa967e` 把健康 reconciliation 合并为一次 registry read，已确认的 owner/stream 不再逐目标重复 ensure 和全量复验；commit `dbfdd8e1` 又将 5 秒失败重试节奏与 30 秒健康巡检节奏分离，最终稳态 30 秒只有 1 次 Risk registry read。

Risk 随后的健康投影显示 `position_subscription_targets=2` 但 `active_subscriptions=0`，进一步定位到其调用 market-hours 时只传 symbol，周日的 `BTC/USDT` 因缺失 `CRYPTO_SPOT` 上下文仍被工作日兜底误判为休市，并主动撤销 Risk owner。Main commit `8128fd01` 根据统一 Crypto symbol 语义补充 Spot/Perpetual sec type；部署后健康投影稳定为 targets `2`、active `2`、failures/retries `0`，BTC/ETH registry 同时保留 `account-service` 与 `risk-service` owner。相关 Risk 状态、订阅协调与配置回归 44 项通过；所有 Risk 重启均经 service-watchdog 执行，Broker Runner 启动时间保持 `2026-08-16T18:53:33.953848463Z`，Gate F recorder 未重启。

用户在 OKX Demo Trading 完成账户模式切换后，Gate C 回读确认 `acctLv=2`、`posMode=net_mode`，BTC/ETH 均为 isolated 2x，Spot 与 Perpetual 两个内部 context 同时 `trading_ready`。Gate E 的零成交路径由 OMS order 24 提交并撤销，broker 成交量为 0；最小往返由 OMS order 25 以 0.01 张买入，随后以同一 Demo adapter 的原生 fail-closed recovery 路径提交唯一一笔 reduce-only 卖出。恢复后的统一 reconciliation 同时识别两笔成交，最终原生挂单 0、非平仓位 0、position risk 0、margin used 0。

Gate E 首次新订单还暴露了一个确定性 freshness 缺陷：funding 的刷新周期与 60 秒风控有效期相同，刷新请求在途时必然形成 `stale_funding` 窗口。Adapter commit `112557f` 把 funding 刷新缩短为 20 秒，保留原 60 秒 fail-closed 风控，相关适配器测试 32 项通过。最终日志审计无 HTTP 500、Traceback 或 secret 泄漏；适配器尚未 ready 的启动窗口出现 4 个预期 503。其后 OKX 上游请求继续多次超时，Perpetual context 按设计进入 `blocked`，一次 reconciliation 返回 503，Spot context 保持 `trading_ready`，账户仍为空仓、零挂单。

Gate E 已通过，Gate A/B 的 continuity FAIL 仍按原证据保留，批准的继续验证例外不把它们改写为 PASS。完成性审计因此在不重启 Runner、不产生任何 mutation 的前提下，于 `2026-08-16T20:15:32Z` 从零并行启动独立 Gate A REST 与 public-stream 四小时窗口；首八分钟内 REST 9 个样本、stream 8 个进度样本均无失败，六类 BTC/ETH mark/index/funding 对象完整，最大 gap 分别为 `1.027s` / `2.123s` / `21.825s`，严格低于 `5s` / `10s` / `60s`。只有两份 summary 均正式 PASS 后才启动独立 Gate B 四小时窗口。

前七次 Phase 5 Gate F flat soak 尝试均已标记为 `INVALIDATED_NOT_COUNTED`。`phase5-gate-f-flat-soak-20260816T1526Z` 暴露两种等价空仓表示，Adapter commit `592c4e2` 已完成规范化。第六次窗口在远端 WebSocket 关闭时暴露 Spot/Perpetual 监听循环的零延迟重连风暴，约 75 秒产生超过 90,000 条重试日志并使 Perpetual reconciliation 返回 503；Adapter commit `8a8a365` 已增加 1/2/4/.../30 秒有上限指数退避。第七次窗口进一步证明 OKX mark/index WebSocket 是按变化推送，连接健康但价格不变时也可能越过 5 秒风控年龄；没有放宽门槛，Adapter commit `a80276c` 在缓存年龄达到 2 秒时按需执行 REST heartbeat，WebSocket 仍为主数据路径，Perpetual 39 项与 Spot 51 项测试通过。Runner 重建后两个 context 均恢复 `trading_ready`，policy readback matches、reconciliation ready、空仓且账户 hash 稳定；新的正式 72 小时窗口 `phase5-gate-f-flat-soak-20260816T1854Z` 已从 2026-08-16T18:55:06Z 零起点启动，所有旧窗口时长与 funding boundary 均不沿用。

完成性审计发现旧版故障演练验证器与 runbook 的 12 项清单不一致：它漏验 funding
duplicate/out-of-order/missing、liquidation missing/jump、Spot/Perpetual channel 注入和
clock skew，也无法证明 REST UNKNOWN 后没有盲重试或 MariaDB 故障时没有调用 broker。Main
commit `2dac6dbf` 将证据契约升级为 `phase5-fault-drill-summary.v2`，要求 12 个正式场景、全部分组
子故障、故障前/中/后三段 fail-closed/reconciliation 证据及明确的零 mutation 证据；validation
全目录 64 项、验证器定向 10 项、Ruff 与 compileall 均 PASS。该硬化只修改离线门禁，没有执行
任何线上故障注入。

逐路径覆盖审计随后发现 Orders 的旧全局风险门禁在 Redis 连接或读取异常时会继续执行，这对
Phase 5 永续风险扩大请求构成 fail-open。Main commit `b20330d8` 将
`CRYPTO_PERPETUAL` 风险扩大请求改为 `risk_global_state_unavailable` fail closed，同时保持经验证
的 reduce-only 紧急平仓例外；同一提交证明 funding ledger 持久化失败时 broker mutation 调用数为
零，并为 Market Data 的跨目标、非法 schema、metadata drift、重复/乱序 sequence 增加
`market_data.perpetual_event_rejected` 结构化告警。Adapter commit `31fd806` 补齐
liquidationPrice 缺失、绝对 clock skew 超过 1000ms、重复 funding ledger 的确定性认证；Risk 回归
证明 liquidation distance `<=20%` 阻断扩大但保留不越零的 reduce-only，Market Data 回归证明
funding 缺失阻断 readiness。相关 Orders/global-risk 27 项、Market Data/Risk 6 项、Perpetual
adapter 42 项及 Ruff 均 PASS。Market Data 与 Orders 已经 service-watchdog 依次重启并恢复健康；
容器内确认加载新门禁代码。Broker Runner 未重启，Gate F 在部署后继续写入成功样本，generation
仍为 1、账户/metadata hash 稳定、持仓与 funding ledger 为空。

funding-position canary 尚未获得独立订单批准，在线故障演练也尚未执行。2026-08-16 的 Gate A public-stream 与 Gate F 正式窗口均保留为 FAIL；用户于 2026-08-20 明确批准快速核验 A-E、重点执行 F。快速核验没有新订单 mutation，也不冒充正式四小时 A/B PASS。`phase5-gate-f-flat-soak-rerun2-20260820T044457Z` 在 Runner generation 变化后停止且没有 terminal summary，已标记 `INVALIDATED_NOT_COUNTED`；替代的正式 flat Gate F 已于 2026-08-20T06:44:39Z 从零启动，仍执行 72 小时和至少 6 个实际 funding boundary 的完整门槛。因此 Phase 5 当前状态为 `GATE_F_RUNNING`，不得标记为 `VALIDATED/COMPLETED`。

Gate F 前置稳定性修复 `9db6058` 处理了 OKX 时钟在允许 skew 内略快于 Runner 时，偶发破坏 `eventTime <= availableAt` 并被下游错误表现为 `index_market_data: HTTPException` 的问题。第三次无效窗口中的成功样本持续保持账户 hash、metadata hash、空仓、零 position risk 和零 funding ledger；其中四个非连续 `stale mark data` 样本之间均有成功样本，未超过 120 秒连续 outage 门槛，但会话中止使整个窗口不具备连续性，不能沿用其时长或 funding boundary 计数。
