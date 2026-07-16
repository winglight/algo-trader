# Phase 5 受控 Broker Adapter 切换部署与恢复手册

## 1. 当前授权边界

Phase 5 代码允许本地部署，但必须保持以下默认值：

```dotenv
BROKER_ADAPTER_SWITCH_ENABLED=false
BROKER_ADAPTER_SWITCH_GATE_ENABLED=false
```

首次启用控制面、首次真实 adapter switch、生产 provider 激活、远程 push 和 package/release 均需单独批准。部署和服务重启不得修改 `broker_runner:active_adapter_id`。

## 2. 组件和服务名称

watchdog allowlist 已从 `config/service_watchdog.env` 核对：

```text
broker-runner
account
orders
market-data
risk
strategy
strategy-spec
```

所有 restart 必须调用：

```text
POST {SERVICE_WATCHDOG_URL}/watchdog/actions/services/{service}/restart
```

主 API、业务服务和前端禁止直接调用 Docker API/CLI。

## 3. Redis 状态

```text
broker_runner:active_adapter_id
broker_adapter_switch:lock
broker_adapter_switch:gate
broker_adapter_switch:current
broker_adapter_switch:operation:{operation_id}
broker_adapter_switch:idempotency:{idempotency_key}
```

- lock：180 秒租约，每 30 秒按 owner token 续租；
- gate：无短 TTL，只有匹配 operation 或 recover 成功才能清除；
- operation/idempotency：7 天保留；
- selection：仅允许 previous→target 或 target→previous CAS。

Redis 检查必须按 `.env` 的 `REDIS_URL` 提取 host/port/password，禁止把密码写入命令历史或本文档。

## 4. 默认关闭部署

1. 确认两个 feature flag 均为 `false`；
2. 运行 Phase 5 自动测试；
3. 通过 watchdog 重启主 API、Orders、Strategy、Strategy Spec、Broker Runner；
4. 确认各服务 health；
5. 确认 selection 未变化、switch gate 不存在；
6. `GET /runtime/broker-adapters` 应返回 404，证明控制面未启用；
7. 原 adapter 交易和策略启动路径执行原有行为。

## 5. 首次真实切换前证据（需另行批准）

批准后仍必须在操作当时重新采集：

- Runner ready、manifest 与 Redis selection 一致；
- current broker open orders 为空且无 partial fill；
- Orders DB active/Unknown orders 为空；
- Account 与 current broker positions 均为零；
- Legacy Strategy 无 starting/running/stopping；
- Strategy Spec deployments 无 starting/running/stopping；
- Risk、Orders、Account、Strategy、Strategy Spec 全部健康；
- target profile installed/configured/protocol compatible；
- target 只读 probe 的 open orders 和 positions 均为空。

不得用人工口头确认替代接口证据，不得自动撤单、平仓或停止策略。

## 6. API 操作

```text
GET  /runtime/broker-adapters
POST /runtime/broker-adapters/{adapter_id}/validate
POST /runtime/broker-adapters/{adapter_id}/activate
GET  /runtime/broker-adapter-switches/{operation_id}
POST /runtime/broker-adapter-switches/{operation_id}/recover
```

activate 必须携带唯一 `Idempotency-Key`。重复 key + 同 target 返回原 operation；重复 key + 不同 target 返回 409。

前端只消费 WebSocket 事件，不轮询 operation。人工诊断可使用 GET operation。

## 7. 正常切换

状态顺序：

```text
gating → validating → staging → restarting_target → verifying_target
→ refreshing_dependents → completed
```

控制面先写 gate，再做 current/target 双端 preflight。通过后 CAS selection，由 watchdog 重启 Runner，验证 ready/manifest，再依次恢复六个依赖服务。发布 `broker.adapter.changed` 后释放 gate。

## 8. Blocked

`blocked` 不修改 selection、不重启服务。operation 保存稳定 blocker code，随后释放 gate 和 lock。必须处理 blocker 后使用新的 idempotency key 发起新 operation；不存在通用 force switch。

人工明确批准在休市等维护窗口保留 previous broker 持仓时，只允许临时设置
`BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED=true`，并在 activate body 同时提交
`allow_current_positions=true` 与非空 `override_reason`。该例外只过滤 previous/current
broker 和 Account 的持仓 blocker，不过滤挂单、partial fill、目标持仓、运行策略或健康
检查；operation 必须持久化授权项与原因。操作结束后必须立即把维护开关恢复为 `false`
并通过 watchdog 重启 API。

## 9. failed_rolled_back

目标启动、manifest 验证或 dependent refresh 失败时：

1. selection 仅从 target CAS 回 previous；
2. watchdog 重启 Runner；
3. 验证 previous ready/manifest；
4. 恢复依赖服务；
5. 成功后记录 `failed_rolled_back` 并释放 gate。

系统不会自动切换到 Sim，除非 Sim 本来就是 previous adapter。

## 10. failed_manual_intervention

rollback 失败时 gate 必须保留，Orders submit、Strategy start 和 Strategy Spec deployment start 持续返回 `broker_adapter_switch_in_progress`。

恢复前必须确认：

- selection 明确等于 previous 或 target；
- current Runner identity 可确定；
- 无挂单、partial fill、持仓或运行策略；
- watchdog 与所有依赖服务可达。

授权后仅允许：

```json
POST /runtime/broker-adapter-switches/{operation_id}/recover
{"action":"rollback_previous"}
```

recover 仍使用 lock/CAS/watchdog/verify，不提供清 gate 或 force switch 捷径。只有 previous adapter 和依赖服务全部恢复后才清 gate。

## 11. API/Redis/watchdog 中断

- Redis 不可达：禁止 activate，已启用业务 gate 时交易副作用 fail closed；
- API 重启：检查 current non-terminal operation；selection 为 target 且 target 可验证时完成 dependent refresh，selection 为 previous 且 previous 可验证时完成 rollback，否则进入 manual intervention；
- watchdog 不可达：进入 rollback；rollback 仍失败则保留 gate；
- gate 缺失但 operation 非终态：标记 manual intervention，禁止猜测恢复路径。

## 12. 禁止事项

- 禁止直接编辑 selection 跳过 CAS；
- 禁止直接删除 gate；
- 禁止把 selection 改成 Sim 作为 fallback；
- 禁止真实 credential probe 或 switch 未经单独批准；
- 禁止在运行策略或有挂单时尝试切换；previous broker 持仓仅可使用上一节的显式、可审计、默认关闭维护例外。
