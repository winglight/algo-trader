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
| 9 | canary 账户 BTC/ETH 从零余额开始，drift fail closed | APPROVED |
| 10 | private WS certification 失败时停在只读，不以 REST polling 降级 | APPROVED |
| 11 | 首次 private/Limit/Market 和每次扩大单独人工确认 | APPROVED |
| 12 | 7 天 Paper soak 为完成门槛 | APPROVED |
| 13 | 本次设计批准不自动授权凭据、部署或任何订单 mutation | APPROVED |

## 4. 审核意见

```text
reviewerComments: 用户明确要求三个仓库开始按设计文档实现，视为开发授权。

requiredChanges:

approvedExceptions:

securityConstraints: 不配置或读取凭据；不联网、部署或提交 Demo/Production 订单。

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
implementationCommit: null
sharedSdkImplementationCommit: null
ccxtWheelSha256: null
imageDigest: null
offlineTests: null
publicReadOnlyGate: null
privateReadOnlyGate: null
limitCanaryGate: null
marketCanaryGate: null
sevenDaySoak: null
secretScan: null
reconciliationResult: null
finalDecision: PENDING
```
