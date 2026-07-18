# Phase 5 受控 Broker Adapter 切换后端最终实施方案

> 状态：`APPROVED_IN_DEVELOPMENT`
> 方案日期：2026-07-15  
> 前置阶段：Phase 4 在线功能验证通过，完整交易日 soak 尚未完成  
> 预计开发时间：8–12 个工作日（不含人工审核与 soak）  
> 本阶段默认影响：控制面 feature flag 关闭；不实现顶部栏 UI 和 Public 安装器

> 审批记录：2026-07-16，Phase 4 验收通过；第 16 节 12 项结论全部确认。授权本地源码、自动测试、隔离 Redis/fake-watchdog 集成和默认关闭部署；首次真实 adapter switch、远程 push、package/release 与生产 provider 激活仍未授权。

## 1. 开始门禁与人工审核

本文件是 Phase 5 开发前的最终设计/修改方案，不是开发授权。只有同时满足以下条件才允许修改 Phase 5 生产源码：

1. 人工验收 Phase 4；
2. 人工批准 Phase 5，并逐条确认第 16 节的 12 项审核结论；
3. 确认 Phase 4 当前本地修改的提交边界；不得覆盖用户已有改动；
4. 确认不执行 adapters push、package/release 发布或生产 provider 激活；
5. 首次真实 adapter switch 仍需单独批准，并在执行前重新取得当时的订单、持仓、策略和 deployment 证据。

未经批准，只允许修改本方案、Phase 4 验证报告和审核记录。

## 2. 阶段目标

提供一个安全、可审计、不可并发、失败可回滚的 adapter 切换后端，使已配置的 `sim`、`ibkr_paper`、`alpaca_paper` 能通过“写入 selection + watchdog 受控重启”切换。

本阶段必须保证：

- 任一时刻只有一个 active adapter；
- 不在 Broker Runner 进程内热替换 adapter；
- 切换开始后，Orders 新订单和 Strategy/Strategy Spec 新启动均被后端 gate 阻断；
- 当前和目标 broker 都没有挂单、partial fill 或非零持仓；
- 目标失败时只回滚到 previous adapter，不自动选择 Sim；
- 回滚失败时保持 gate，并进入人工干预终态；
- 所有状态由后端通过 WebSocket 主动推送，前端不轮询。

## 3. 当前代码评估与最小增量

现有代码已经具备：

- Broker Runner profile registry 和只读 `GET /broker/profiles`；
- Redis active selection key `broker_runner:active_adapter_id`；
- Broker Runner 启动时读取 selection，缺失时使用安装默认值；
- Broker manifest/capabilities/ready/account/positions/open-orders 接口；
- Orders、Legacy Strategy、Strategy Spec 的 asset capability gate；
- 主 API 委托 service-watchdog 重启业务容器的通用路径；
- Redis 服务发现、系统 WebSocket、audit reporter；
- Phase 0 已确认的 Orders/Account/Strategy/Deployment authoritative preflight 数据源。

Phase 5 不改订单数据模型、不改 adapter protocol、不改数据库 schema，也不重写 Runner lifecycle。增量仅包含 control plane、selection writer、全局 gate、preflight、restart/verify/rollback 和事件投影。

## 4. 明确不做的范围

- 不做 Runner 进程内热切换；
- 不做 force switch；
- 不在有挂单、partial fill、持仓或运行策略时自动平仓/撤单/停止策略；
- 不把未配置 profile fallback 到 Sim/IB；
- 不实现顶部栏 selector、确认对话框或前端业务判断（Phase 6）；
- 不修改 Public 安装器（Phase 7）；
- 不发布 adapters wheel/package；
- 不支持跨 broker 同时交易；
- 不把 inactive 且不兼容的策略作为切换 blocker；它们保留，但在目标 adapter 下启动时由 capability gate 拒绝。

## 5. 控制面组件与依赖边界

新增组件：

```text
Main API / runtime routes
        |
BrokerAdapterSwitchOrchestrator
        |
        +-- RedisSwitchStore
        +-- BrokerRunnerControlClient
        +-- OrdersPreflightClient
        +-- AccountPreflightClient
        +-- StrategyPreflightClient
        +-- StrategySpecPreflightClient
        +-- WatchdogActionClient
        +-- AuditEventReporter
        +-- System WebSocket publisher
```

依赖规则：

- orchestration 放在主 API/control plane；
- 各业务状态只通过 HTTP/Redis protocol 读取，不直接 import 业务服务代码；
- Broker Runner 只读取 active selection，不负责切换事务；
- active selection 的写权限只属于 orchestrator store；
- 前端和业务服务不得调用 Docker API/CLI；
- watchdog 是唯一容器 restart 执行者。

## 6. 状态机

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> gating: activate(target)
    gating --> validating: gate acquired
    validating --> blocked: preflight/profile/capability failed
    validating --> staging: all checks passed
    staging --> restarting_target: selection CAS previous->target
    restarting_target --> verifying_target: watchdog restart completed
    verifying_target --> refreshing_dependents: ready + manifest match
    refreshing_dependents --> completed: dependents ready, gate released
    restarting_target --> rolling_back: restart failed
    verifying_target --> rolling_back: timeout/mismatch/not-ready
    refreshing_dependents --> rolling_back: dependent refresh failed
    rolling_back --> failed_rolled_back: previous ready and dependents restored
    rolling_back --> failed_manual_intervention: previous recovery failed
    blocked --> idle: gate released
    completed --> idle
    failed_rolled_back --> idle
```

终态固定为：

- `completed`；
- `blocked`；
- `failed_rolled_back`；
- `failed_manual_intervention`。

不得用模糊的 `failed` 隐藏 active adapter 和 gate 状态。

## 7. Redis keys、锁、幂等和恢复

默认 key：

```text
broker_runner:active_adapter_id
broker_adapter_switch:lock
broker_adapter_switch:gate
broker_adapter_switch:current
broker_adapter_switch:operation:{operation_id}
broker_adapter_switch:idempotency:{idempotency_key}
```

规则：

- lock 使用唯一 token、`SET NX PX`、180 秒 TTL，并每 30 秒续租；
- unlock 必须 compare-and-delete，不能删除其他实例的锁；
- gate 保存 operation ID、previous/target、created_at UTC，不依赖短 TTL 自动消失；
- operation 保存状态、步骤、UTC 时间、actor、correlation ID、blockers、错误码和恢复信息，不保存 secret/account number；
- operation 与 idempotency 记录默认保留 7 天；
- active selection 使用 compare-and-set：只有当前值仍等于 previous 才能写 target；
- 相同 `Idempotency-Key + target` 返回同一 operation；相同 key 不同 target 返回 409；
- API 启动时检查非终态 operation：能确定安全状态则继续 verify/rollback；无法确定则转 `failed_manual_intervention` 并保留 gate；
- Redis 不可达时禁止切换，不能使用内存锁或本地文件 fallback。

## 8. 双端 authoritative preflight

### 8.1 先 gate，后检查

顺序固定：

1. 获取 switch lock；
2. 写入全局 gate；
3. 再执行 preflight；
4. preflight 结束前再次读取 selection 和 current broker identity；
5. 任何 blocker 都记录 operation，随后安全释放 gate/lock。

这样可关闭“检查通过后又有新订单/策略启动”的竞态窗口。

### 8.2 当前 adapter blocker

必须同时检查：

- Broker Runner ready、manifest adapter ID 与 selection 一致；
- Broker Runner open orders 为空；
- open order 中 `filled > 0 && remaining > 0` 视为 partial fill blocker；
- Orders DB active statuses 为空，包括 PendingSubmit、PreSubmitted、Submitted、Unknown/待对账状态；
- Account/Broker positions 全部绝对数量小于统一 epsilon；
- Legacy Strategy 没有 starting/running/stopping；
- Strategy Spec deployments 没有 starting/running/stopping；
- Orders、Account、Strategy、Strategy Spec、Risk 任一必要服务不可达即 fail closed；
- 已有另一 operation 或 gate 即 blocker。

### 8.3 目标 profile blocker

目标必须：

- 位于 enabled profile allowlist；
- installed/configured/protocol compatible；
- 不是当前 active adapter；
- 通过 Broker Runner 的受限 profile validation；
- 临时 validation 只允许 account/open-orders/positions 只读 probe，不注册事件 handler、不允许 order side effect，并在 finally 关闭；
- 目标 broker 自身 open orders、partial fill 和非零 positions 也必须为零；
- target validation 不得连接未被用户选择验证的其他 profile。

Sim validation 不需要凭据，返回确定的空账户状态。

### 8.4 inactive 策略

不扫描并阻断所有 inactive 策略，否则已有 MNQ 策略会永久阻止切换到 Alpaca。inactive 策略保留；用户之后启动时由现有 capability gate 返回业务拒绝。

## 9. API 与错误契约

主 API 新增：

```text
GET  /runtime/broker-adapters
POST /runtime/broker-adapters/{adapter_id}/validate
POST /runtime/broker-adapters/{adapter_id}/activate
GET  /runtime/broker-adapter-switches/{operation_id}
POST /runtime/broker-adapter-switches/{operation_id}/recover
```

约束：

- activate 必须带 `Idempotency-Key`；
- validate 无副作用，不写 selection；
- activate 返回 202 和 operation projection；
- recover 只用于 `failed_manual_intervention`，仍不提供 force switch，只允许重新 verify previous/target 或执行明确 rollback；
- 普通 blocker 返回 operation 的业务状态和稳定 code，不作为 500；
- Redis、watchdog、程序异常、目标启动失败属于 system failure；
- API 不返回 credential、account ID、native headers 或内部 Docker metadata；
- OpenAPI 明确列出所有状态和 blocker codes。

稳定错误码至少包括：

```text
broker_switch_in_progress
broker_switch_target_not_available
broker_switch_target_not_configured
broker_switch_target_probe_failed
broker_switch_current_not_ready
broker_switch_open_orders_present
broker_switch_partial_fill_present
broker_switch_positions_present
broker_switch_strategy_running
broker_switch_deployment_running
broker_switch_preflight_unavailable
broker_switch_selection_changed
broker_switch_target_not_ready
broker_switch_manifest_mismatch
broker_switch_rollback_failed
```

## 10. 全局 gate 接线

共享 gate reader 放在 `packages/ati-shared-sdk/src/ati_shared_sdk/common`，只读取 Redis protocol，不依赖主 API。

必须在产生副作用前检查：

- Orders：submit、intent submit；cancel/reconcile 仍允许，便于恢复；
- Legacy Strategy：start/restart/activate；
- Strategy Spec：deployment start/restart；
- 任何后续自动启动入口。

gate 命中返回 `broker_adapter_switch_in_progress`，包含 operation ID/correlation ID，不包含 target credential。仅前端禁用按钮不算实现。

`failed_manual_intervention` 时 gate 持续存在；只有 recover 成功或经运行手册完成一致性验证后才能由受权接口清除。

## 11. 重启、验证与 dependent refresh

### 11.1 Target 切换

1. CAS 写 target selection；
2. 通过 watchdog restart `broker-runner`；
3. 等待 `readyz=200`；
4. 验证 manifest/profile ID 精确等于 target；
5. 验证 connection state connected；
6. 通过 watchdog 依次重启/恢复依赖服务：
   - Account；
   - Orders；
   - Market Data；
   - Risk；
   - Strategy；
   - Strategy Spec；
7. 验证各服务 health/ready、Broker manifest cache 和 Market Data/Risk subscription 状态；
8. 发布 `broker.adapter.changed`，最后释放 gate。

开发开始前必须从当前 watchdog allowlist 核对准确 service name；不得猜测或绕过 watchdog。

### 11.2 Rollback

目标 restart/verify/dependent refresh 任一步失败：

1. CAS 将 selection 从 target 恢复 previous；
2. watchdog restart Broker Runner；
3. 验证 previous ready + manifest match；
4. 重新恢复依赖服务；
5. 成功则终态 `failed_rolled_back` 并释放 gate；
6. 失败则 `failed_manual_intervention`，保留 gate 和 operation。

回滚是同一事务的故障恢复，不是 adapter fallback。任何时候都不自动选择 Sim。

## 12. WebSocket、审计与可观测性

后端主动推送：

```text
broker.adapter.switch.started
broker.adapter.switch.validating
broker.adapter.switch.blocked
broker.adapter.switch.restarting
broker.adapter.switch.verifying
broker.adapter.switch.rolling_back
broker.adapter.switch.completed
broker.adapter.switch.failed
broker.adapter.changed
```

每个事件包含 operation ID、previous/target、状态、UTC timestamp、correlation ID 和脱敏 blocker summary。

要求：

- 不增加前端 polling；
- state transition、watchdog action、selection CAS、ready/manifest verify 全部写 audit；
- metrics 至少包括 operation count、duration、blocked reason、rollback count、manual intervention count；
- 日志不得记录 credential/account number；
- 重复事件通过 operation ID + transition sequence 去重。

## 13. 修改范围与批次

### 13.1 预计核心文件

```text
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker_switch/**
src/broker_runner/active_selection.py
src/broker_runner/profile_registry.py
src/broker_runner/application.py
src/server/routes/broker_runtime.py
src/server/services/broker_switch.py
src/server/application.py
src/orders/service.py
src/strategy_service/**
src/strategy_spec_service/**
packages/ati-shared-sdk/src/ati_shared_sdk/common/runtime_control.py
tests/broker_runner/**
tests/orders/**
tests/strategy_service/**
tests/strategy_spec_service/**
tests/server/**
docs/specification.md
docs/broker_runner/**
```

不修改 adapters vendor trading 实现；若 profile validation 必须扩展 SDK contract，停止开发并重新审核，不直接破坏 protocol 1.0。

### 13.2 开发批次

Batch A（串行）：冻结 state machine、Redis schema、API DTO、blocker codes 和 recovery contract。

Batch B（部分并行）：

- B1：Redis store/lock/CAS/idempotency；
- B2：只读 preflight clients 和 profile validation；
- B3：gate reader 及 Orders/Strategy/SPEC 接线。

Batch C（串行）：orchestrator、watchdog actions、verify、rollback、startup recovery。

Batch D（可并行）：WebSocket projection、audit/metrics、OpenAPI、runbook。

Batch E（串行）：Sim→Alpaca→Sim、Sim→IB→Sim 集成验证和 failure injection。

核心状态机、selection writer 和 rollback 不允许多人/多流程并行修改同一文件。

## 14. 验证方法

### 14.1 自动测试

- Redis lock 竞争：并发 activate 只有一个进入 gating；
- lock owner/token/TTL/renewal/CAS；
- idempotency same-key same-target 与 key conflict；
- 每个 blocker 独立 fixture；
- current 和 target open order/partial fill/position 双端检查；
- gate race：gate 后提交订单/启动策略必定拒绝；
- validate 无 selection/订单副作用；
- target ready timeout、manifest mismatch、watchdog 失败；
- rollback success 和 rollback failure；
- API crash 后 operation recovery；
- Redis 不可达 fail closed，无 fallback；
- inactive incompatible strategy 不阻止切换，但启动被 capability gate 拒绝；
- WebSocket transition 顺序、去重且无 polling；
- secret/account/log redaction。

### 14.2 本地集成

在无挂单、无持仓、无运行策略前提下串行执行：

1. Sim→Alpaca→Sim；
2. Sim→IBKR Paper→Sim；
3. target credential invalid，验证 rollback；
4. target manifest mismatch，验证 rollback；
5. rollback restart failure，验证 gate 保留和 recover runbook；
6. 切换期间并发 submit/start，验证 409；
7. 切换后 Market Data/Account/Orders/Risk/Strategy 读取新 manifest 并恢复。

首次真实切换需要单独人工批准；自动测试使用 fake watchdog/isolated Redis，不改变当前 active adapter。

## 15. 部署、运行与回滚文档

Phase 5 必须同步输出：

```text
docs/broker_runner/phase-5-controlled-adapter-switch-implementation-plan.md
docs/broker_runner/phase-5-deployment-runbook.md
docs/broker_runner/phase-5-verification-report.md
docs/specification.md
```

runbook 必须包含：

- feature flag 和默认关闭配置；
- Redis keys/TTL/检查命令；
- operation/blocker 查询；
- 切换前订单、partial fill、持仓、策略、deployment 证据；
- watchdog service allowlist 和 action；
- 正常切换；
- failed_rolled_back；
- failed_manual_intervention；
- API/Redis/watchdog 中断恢复；
- gate 安全清除的必要证据；
- 恢复到 previous adapter 的步骤。

部署默认只加载代码并保持 switch API disabled。不得在部署时自动修改 active selection。首次启用和首次真实 switch 分别等待人工批准。

## 16. 请求人工确认的 12 项审核结论

请逐条确认：

1. Phase 5 只实现后端受控切换，不实现顶部栏 UI 和 Public 安装器；
2. 采用 selection + watchdog restart，不做 Runner 进程内热替换；
3. 首版无 force switch，不自动撤单、平仓或停止策略；
4. current 与 target broker 都必须无 open/partial-filled orders、无非零 position；
5. inactive 不兼容策略不阻止切换，但之后启动必须由 capability gate 拒绝；
6. 切换先写全局 gate，再做 preflight；Orders submit 和 Strategy/SPEC start 必须后端阻断；
7. Redis 是唯一 operation/lock/gate/selection 状态源；Redis 不可达时 fail closed，不允许内存 fallback；
8. active selection 必须 CAS，activate 必须幂等，任何并发切换只有一个成功进入状态机；
9. 目标失败只回滚 previous adapter，禁止自动选择 Sim；
10. rollback 失败进入 `failed_manual_intervention` 并保留 gate，禁止自动清除；
11. 所有容器重启只通过 service-watchdog HTTP action，依赖服务按 runbook 恢复并验证；
12. Phase 5 本地开发/测试不授权真实 adapter switch、远程 push、package/release 发布或生产激活，这些仍需分别批准。

建议审批文本：

> 验收 Phase 4，通过；批准 Phase 5 开发，并确认 Phase 5 最终实施方案第 16 节的 12 项审核结论；允许本地源码开发、自动测试、隔离 Redis/fake-watchdog 集成和默认关闭部署，但首次真实 adapter switch、远程 push、package/release 发布和生产 provider 激活仍需分别单独批准。
