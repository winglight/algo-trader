# SCREENER_ONE_SHOT Deployment 详细设计

状态：设计基线，尚未开发

适用范围：本地 Algo Trader / Screeners V1 后续阶段

依赖：Screeners、Strategy Spec、Broker Runner、Orders、Positions、Risk

## 1. 结论

自动交易不应通过“反复修改普通 Deployment 的 `symbolOverride`”实现，也不应创建一个多余的父级 Deployment。

新增一种与普通 Deployment 平级的特殊类型：

```text
FIXED_SYMBOL          普通 Deployment，创建时绑定固定 Symbol
SCREENER_ONE_SHOT     特殊 Deployment，创建时绑定 Screener，不绑定 Symbol
```

`SCREENER_ONE_SHOT` 的一个实例只执行一个完整交易周期：

```text
选择 Screener + Strategy
        ↓
等待 Screener 候选
        ↓
原子领取一个 Symbol
        ↓
持久化 Symbol 并构造订阅
        ↓
自动启动 Strategy
        ↓
首次开仓
        ↓
完成平仓并回到空仓
        ↓
自动停止，进入终态
```

它不是会不断换股的容器。Symbol 一旦领取，在该 Deployment 的整个生命周期内不可再次修改；若要交易下一个候选，必须新建或显式重新布置一个新的 `SCREENER_ONE_SHOT` Deployment。

## 2. 不采用的方案

### 2.1 不更新运行中的普通 Deployment Symbol

现有 Strategy Spec 的 Deployment 更新接口能够修改 `symbolOverride`，但运行时切换 Symbol 同时影响：

- Broker Runner 行情订阅；
- Historical Cache 目标；
- Strategy runtime state；
- Risk/EE 注册；
- working orders、position group 和审计关联；
- 重启前后的信号与订单幂等边界。

直接更新会让旧 Symbol 的状态与新 Symbol 的行情落入同一个 Deployment，无法证明交易隔离，因此禁止用于 Screener 自动交易。

### 2.2 不引入父 Deployment / 子 Deployment

父子模型会增加第二套 Deployment 生命周期、权限、状态聚合和报表口径，而本需求只需要“延迟绑定 Symbol 的单次 Deployment”。

因此 `SCREENER_ONE_SHOT` 本身就是可运行 Deployment；领取 Symbol 前处于等待态，领取后使用现有 Strategy runtime 执行。

### 2.3 不把 Screener 结果当作 BUY Signal

Screener 只提供交易对象。是否入场、方向、数量、退出条件仍完全由绑定的 Strategy Spec、Risk 和 Orders 决定。

## 3. 用户流程

### 3.1 创建

用户在 Screener 详情弹窗的“动作”页增加自动化：

```text
Deployment 类型    Screener one-shot
Screener            Small Cap - High of Day Momentum
Strategy            Momentum Breakout · v3
Runtime Profile     Paper default
候选策略             First ranked eligible candidate
最长等待时间          可选，默认到 Screener 本次运行时段结束
```

创建时：

- 必须选择一个 Screener 和一个已发布、可部署的 Strategy version；
- 不显示 Symbol 输入框；
- `symbolOverride` 必须为空；
- 默认浏览器通知不受此设置影响；
- 创建成功后状态为“等待候选”，不能由用户直接 Start。

### 3.2 等待与领取

创建时间记为 `armedAt`。进入等待态时，Strategy Spec 先向 Screeners 获取一次带版本号的当前合格候选快照；快照为空时，再等待后续 qualified 事件。这里是一次初始化读取加事件订阅，不是定时轮询。

快照中仍然合格且未过期的候选可以被领取，即使它的 `qualifiedAt` 早于 `armedAt`。系统以 `observedAt >= armedAt` 证明该候选是在 Deployment armed 后由 Screeners 重新确认并交付，不能直接使用创建前缓存的一份前端列表。

默认选择策略：

```text
FIRST_RANKED_AVAILABLE
```

“第一个”指通过 asset、contract、duplicate、capacity 和 Risk 预检后的第一名，不是前端数组顺序。Screeners 服务生成稳定顺序：

1. `selectionRank` 升序，即候选列表第一名优先；
2. 同一排名使用 `qualifiedAt` 升序；
3. 最后使用 `symbolKey` 升序作为确定性 tie-breaker。

领取必须由 Strategy Spec 服务通过数据库 compare-and-set 原子完成。多个候选同时到达时，一个 Deployment 最多成功领取一个 Symbol。第一名未通过门禁时继续检查同一快照中的下一名；任何 Symbol 一旦落库，绝不因为后续出现更高排名而替换。

绑定精确到创建时的 `definitionRevision`。若该 revision 正在运行，则继续等待其候选；若在分配前被替换且不再产生候选，Deployment 进入 `SCREENER_REVISION_REPLACED`，要求用户创建或重新布置一个新的 one-shot，不能静默跟随已修改的筛选规则。

### 3.3 自动启动

领取成功后必须先提交一个事务，持久化：

- `assignedSymbol`；
- Screener candidate/event identity；
- contract identity；
- assignment time；
- selection evidence；
- Strategy version 和 Screener revision 快照。

只有事务提交成功后，才构造 subscription bindings、runtime state 和 Risk/EE projection，并调用现有 Strategy Spec start 流程。

启动失败时保留已经领取的 Symbol，进入 `START_FAILED`。重试只能针对同一个 Symbol，不能跳到下一个候选。

### 3.4 单次交易完成

“完成一次开仓 + 平仓”不能通过订单数量猜测，必须使用 Deployment 维度的净持仓投影：

1. Deployment 启动后处于 `WAITING_FOR_ENTRY`；
2. 该 Deployment 的净持仓第一次从 0 变为非 0，进入 `IN_POSITION`，并持久化 `openedAt`；
3. 已经进入过 `IN_POSITION` 后，净持仓回到 0，且不存在 working entry/exit orders，进入 `COMPLETING`；
4. 禁止新信号和新订单，执行现有 stop 清理；
5. 清理成功后进入 `COMPLETED`，普通 Deployment `status` 显示 `stopped`，停止原因为 `screener_one_shot_completed`。

从未开仓而保持空仓不算完成。策略无信号、下单被拒绝或等待超时必须进入明确状态，不能伪装成成功交易。

## 4. 数据模型

### 4.1 Strategy Spec Deployment 扩展

建议对现有 deployment 表增加以下字段；普通记录使用兼容默认值：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `deployment_type` | enum/varchar | `FIXED_SYMBOL` | `FIXED_SYMBOL` / `SCREENER_ONE_SHOT` |
| `screener_id` | varchar nullable | null | 绑定的 Screener identity |
| `screener_revision` | int nullable | null | 创建时观察到的 revision |
| `selection_policy` | varchar nullable | null | V1 仅 `FIRST_RANKED_AVAILABLE` |
| `one_shot_state` | varchar nullable | null | one-shot 状态机 |
| `armed_at` | datetime nullable | null | 开始接收候选的时间 |
| `assigned_symbol` | varchar nullable | null | 原子领取后固定，不可修改 |
| `assigned_symbol_key` | varchar nullable | null | Screeners canonical identity |
| `assigned_contract_json` | JSON nullable | null | conId/exchange/currency/secType 快照 |
| `assigned_candidate_id` | varchar nullable | null | 候选 identity |
| `assigned_event_id` | varchar nullable | null | 触发事件 identity（若有） |
| `assigned_at` | datetime nullable | null | 领取时间 |
| `opened_at` | datetime nullable | null | 首次非零净持仓时间 |
| `flattened_at` | datetime nullable | null | 开仓后首次安全归零时间 |
| `completed_at` | datetime nullable | null | 自动停止完成时间 |
| `completion_reason` | varchar nullable | null | 完成/超时/人工停止/失败原因 |
| `one_shot_version` | int | 0 | compare-and-set 乐观锁 |

约束：

```text
deployment_type = FIXED_SYMBOL
  => screener_id IS NULL

deployment_type = SCREENER_ONE_SHOT AND one_shot_state = WAITING_FOR_SYMBOL
  => screener_id IS NOT NULL AND assigned_symbol IS NULL

deployment_type = SCREENER_ONE_SHOT
  AND one_shot_state IN (
    SYMBOL_ASSIGNED, START_FAILED, WAITING_FOR_ENTRY,
    IN_POSITION, COMPLETING, COMPLETED, ENTRY_TIMEOUT,
    RECOVERY_REQUIRED
  )
  => assigned_symbol IS NOT NULL
```

不能只把上述内容塞入 `runtimeOverride._screenerSource`。该 JSON 可以继续保存审计来源，但类型、等待态、Symbol 领取和完成态必须是可查询、可加约束的一级字段。

### 4.2 Candidate delivery ledger

新增 `strategy_spec_screener_candidate_deliveries`：

| 字段 | 说明 |
|---|---|
| `delivery_id` | 事件 ID，或 `snapshotVersion:candidateId` 组成的快照交付 ID |
| `screener_id` / `screener_revision` | 来源 |
| `run_id` | Screener runtime |
| `candidate_id` / `symbol_key` / `symbol` | 候选 identity |
| `qualified_at` / `selection_rank` | 稳定排序证据 |
| `observed_at` / `snapshot_version` | armed 后重新确认该候选的证据 |
| `delivery_source` | SNAPSHOT / EVENT |
| `payload_json` | 有界字段与 classification 快照 |
| `received_at` | Strategy Spec 接收时间 |
| `status` | RECEIVED / CLAIMED / IGNORED / FAILED |

唯一键至少包含 `(deployment_id, delivery_id)`；事件本身另以 `event_id` 全局去重。这样同一候选可以交付给不同 one-shot，同时 Redis at-least-once、快照重读和事件交叠不会让同一 Deployment 重复领取。

### 4.3 Assignment audit

新增或复用 Strategy Spec event store，记录：

- `strategy_spec.deployment.screener_armed`；
- `strategy_spec.deployment.screener_candidate_received`；
- `strategy_spec.deployment.screener_symbol_assigned`；
- `strategy_spec.deployment.screener_start_failed`；
- `strategy_spec.deployment.one_shot_opened`；
- `strategy_spec.deployment.one_shot_flattened`；
- `strategy_spec.deployment.one_shot_completed`。

## 5. 状态机

```text
DRAFT
  └─ create/arm ─→ WAITING_FOR_SYMBOL

WAITING_FOR_SYMBOL
  ├─ atomic claim ─→ SYMBOL_ASSIGNED
  ├─ deadline ─────→ EXPIRED
  ├─ bound revision replaced ─→ SCREENER_REVISION_REPLACED
  └─ user cancel ──→ CANCELLED

SYMBOL_ASSIGNED
  ├─ start ok ─────→ WAITING_FOR_ENTRY
  └─ start failed ─→ START_FAILED

START_FAILED
  ├─ retry same symbol ─→ WAITING_FOR_ENTRY
  └─ user cancel ───────→ CANCELLED

WAITING_FOR_ENTRY
  ├─ net position != 0 ─→ IN_POSITION
  ├─ entry timeout ─────→ ENTRY_TIMEOUT
  └─ user stop ─────────→ CANCELLED

IN_POSITION
  ├─ net position = 0 and no working orders ─→ COMPLETING
  └─ runtime/risk failure ───────────────────→ RECOVERY_REQUIRED

COMPLETING
  ├─ stop cleanup ok ─→ COMPLETED
  └─ cleanup failed ──→ RECOVERY_REQUIRED
```

终态：`COMPLETED`、`EXPIRED`、`SCREENER_REVISION_REPLACED`、`ENTRY_TIMEOUT`、`CANCELLED`。

`RECOVERY_REQUIRED` 不是成功终态，必须保留告警并允许管理员执行安全恢复。

`COMPLETED` Deployment 不允许再次 Start，也不允许清空 Symbol 后重新使用。

## 6. Screeners 服务修改边界

### 6.1 新事件

Screeners Runtime 在候选完成全部过滤并首次进入合格集合时，持久化并发布：

```json
{
  "schemaVersion": "screener.candidate-qualified.v1",
  "eventId": "candidate-event-...",
  "screenerId": "small-cap-hod",
  "definitionRevision": 4,
  "runId": "run-...",
  "candidateId": "candidate-...",
  "symbolKey": "conid:12345",
  "symbol": "ABCD",
  "contract": {
    "conId": 12345,
    "secType": "STK",
    "exchange": "SMART",
    "currency": "USD"
  },
  "qualifiedAt": "...",
  "observedAt": "...",
  "candidateSnapshotVersion": 27,
  "selectionRank": 1,
  "fields": {
    "price": 5.12,
    "relative_volume": 8.4,
    "sector": "Technology",
    "industry": "Software"
  }
}
```

该事件不同于 `NEW_HIGH_OF_DAY`：候选进入最终结果即可交付，是否需要等待 HOD 事件由将来的 selection policy 明确选择。V1 one-shot 默认使用最终合格候选，不隐式把 HOD 当成买入信号。

### 6.2 当前候选快照与稳定顺序

当前候选查询主要按 `last_seen_at` 排序，不足以定义自动交易的“第一个”。开发时必须增加并持久化：

- `qualified_at`；
- `selection_rank`；
- `candidate_id`。

页面顺序与自动选择必须使用同一个后端排序契约，前端不能自行排序后决定交易对象。

Screeners 还必须提供一个服务间当前候选快照读取能力。响应至少包含 `snapshotVersion`、`observedAt` 和按上述契约排序的 candidates。Strategy Spec armed 后的交付顺序为：

1. 建立 qualified event 消费位置；
2. 读取一次当前快照；
3. 原子领取快照中的第一名；
4. 若快照为空，则消费建立位置之后的增量事件；
5. 用 `candidateId + snapshotVersion/eventId` 去重，消除快照与事件交叠。

这一顺序既不会漏掉建立订阅期间产生的候选，也不会引入接口轮询。

### 6.3 不负责启动 Strategy

Screeners 只发布并持久化候选。领取、Symbol 落库、Strategy 启动和 one-shot 完成判断全部由 Strategy Spec 服务负责，避免跨服务双写 Deployment 状态。

## 7. Strategy Spec 服务修改边界

### 7.1 创建 API

扩展现有创建接口：

```http
POST /spec/deployments
```

```json
{
  "deploymentType": "SCREENER_ONE_SHOT",
  "packageId": 12,
  "versionId": 34,
  "runtimeProfileKey": "strategy-spec-service-default",
  "screenerBinding": {
    "screenerId": "small-cap-hod",
    "selectionPolicy": "FIRST_RANKED_AVAILABLE"
  }
}
```

校验：

- `symbolOverride` 禁止传入；
- Screener 必须存在、可运行且当前 Adapter 与 Strategy asset capability 相容；
- package/version 必须已发布；
- V1 自动启动仅允许 Paper/Sim；
- 同一用户可创建多个 one-shot，但必须受账户级 armed/running 数量限制。

### 7.2 Start API 门禁

```http
POST /spec/deployments/{id}/start
```

对 `WAITING_FOR_SYMBOL` 返回 `409 screener_one_shot_waiting_for_symbol`。前端不显示可用 Start 按钮。

内部自动启动只能在 `SYMBOL_ASSIGNED` 且 assignment 事务已经提交后执行。

### 7.3 Candidate coordinator

Strategy Spec 增加 candidate coordinator。armed 流程和 durable consumer 共用同一领取函数：

1. 创建 one-shot 的事务提交后，先保存 durable event consumer cursor；
2. 请求一次绑定 `screener_id + definition_revision` 的版本化当前候选快照；
3. 按稳定顺序对每个候选执行兼容性与风险预检，并写 delivery ledger 去重；
4. 快照没有可领取候选时，继续消费 cursor 之后的 `screener.candidate.qualified`；
5. event consumer 查询精确匹配 `screener_id + definition_revision` 且 `WAITING_FOR_SYMBOL` 的 Deployment；
6. 多个等待 Deployment 按 `armed_at, deployment_id` 稳定排序；
7. 对每个 Deployment 执行 compare-and-set：

```sql
UPDATE strategy_spec_deployments
SET assigned_symbol = ?, one_shot_state = 'SYMBOL_ASSIGNED', one_shot_version = one_shot_version + 1
WHERE deployment_id = ?
  AND deployment_type = 'SCREENER_ONE_SHOT'
  AND one_shot_state = 'WAITING_FOR_SYMBOL'
  AND assigned_symbol IS NULL
  AND one_shot_version = ?
```

8. 只有影响 1 行才视为领取成功；
9. 提交后异步执行现有 start pipeline。

一个候选是否允许被多个独立 one-shot Deployment 领取由账户策略决定。V1 建议默认允许不同 Deployment 各自领取，但对相同 `strategy version + symbol` 使用现有 active duplicate guard，防止同策略重复开仓。

## 8. 一次交易完成判定

### 8.1 权威数据源

完成判定必须使用 Orders/Positions 已有的 Deployment identity：

- `deploymentId`；
- `positionGroupId`（如适用）；
- `symbol`；
- working order status。

不得使用账户总持仓判断，因为同一 Symbol 可能同时由手动交易或其他策略持有。

### 8.2 判定规则

```text
hasOpened = persisted opened_at is not null
netQuantity = sum(position quantities owned by this deployment)
hasWorkingOrders = exists working order owned by this deployment

WAITING_FOR_ENTRY + abs(netQuantity) > epsilon
  => IN_POSITION

IN_POSITION + abs(netQuantity) <= epsilon + !hasWorkingOrders
  => COMPLETING
```

部分成交后持仓非零即算已经开仓。部分平仓不完成；必须净持仓归零且所有相关 working orders 终止。

### 8.3 自动停止顺序

1. 原子切换为 `COMPLETING`，阻止新的 Strategy evaluation 产生订单；
2. 再次核对净持仓为零；
3. 取消仍存在但不应继续执行的非持仓订单；
4. 调用现有 stop pipeline 释放行情、历史缓存、Risk/EE 注册；
5. 写 `COMPLETED`、`completed_at` 和完成原因；
6. 发布 Deployment runtime update 和浏览器通知。

若第 2 步发现持仓重新非零，进入 `RECOVERY_REQUIRED`，不得直接停止并遗留裸仓。

## 9. 故障恢复与幂等

| 故障点 | 恢复规则 |
|---|---|
| Candidate Redis 重复投递 | delivery 唯一键去重 |
| 两个候选并发到达 | `one_shot_version` compare-and-set 仅允许一个成功 |
| Symbol 已落库、进程在 start 前崩溃 | 重启扫描 `SYMBOL_ASSIGNED`，只重试同一 Symbol |
| start 成功、状态更新前崩溃 | 根据现有 runtime/run_id 幂等恢复，不创建第二个 runtime |
| 开仓后进程崩溃 | 从 Deployment position projection 恢复为 `IN_POSITION` |
| 平仓事件重复 | `flattened_at`/状态 compare-and-set，只执行一次 stop |
| stop 部分失败 | `RECOVERY_REQUIRED`，不标记 `COMPLETED` |
| Screener 停止且尚未分配 | 保持等待到 deadline，随后 `EXPIRED` |
| 绑定 revision 被替换 | 不跟随新规则，进入 `SCREENER_REVISION_REPLACED` |
| Adapter 切换 | 沿用 broker switch gate；WAITING 和非终态 one-shot 都计入阻断 |

## 10. 权限与风险门禁

- 继续使用当前 Screeners 平台管理员可见性门禁；
- 创建 one-shot 需要 Screeners 与 Strategy deployment 双重 entitlement；
- V1 只允许 Paper/Sim，Live 必须另立产品开关和验收阶段；
- one-shot 必须计入最大活动 Deployment、Symbol duplicate、账户风险和资金门禁；
- 等待态不占行情订阅，但计入 armed Deployment 限额；
- Symbol 分配后立即占用订阅与 active Deployment 配额；
- 浏览器通知固定开启，至少通知分配、启动失败、开仓、完成和恢复异常。

## 11. 前端设计

### 11.1 Screener 创建向导

不出现 one-shot Deployment 配置。创建 Screener 只定义筛选逻辑和运行时段。

### 11.2 Screener 详情弹窗

“动作”页包含：

- 固定浏览器通知；
- 可选 Telegram；
- 候选手动加入 Watch List；
- 选择某个 Symbol 创建普通 `FIXED_SYMBOL` Deployment；
- “增加自动化”打开 `SCREENER_ONE_SHOT` 创建弹窗。

自动化弹窗选择 Screener（默认当前）、Strategy version、Runtime Profile 和等待 deadline，不显示 Symbol。

### 11.3 Deployment 页面

one-shot 行显示：

```text
Type: Screener one-shot
Source: Small Cap - HOD
Symbol: Waiting… / ABCD
State: Waiting for candidate / Waiting for entry / In position / Completed
```

`WAITING_FOR_SYMBOL` 时 Start disabled；`COMPLETED` 时只能查看或复制为新 Deployment。

## 12. API 与事件清单

新增/扩展：

```text
POST /spec/deployments
  deploymentType + screenerBinding

GET /spec/deployments/{id}
  projection includes oneShotState and screenerBinding

POST /spec/deployments/{id}/cancel
  cancel waiting/start-failed one-shot

POST /internal/spec/screener-candidates
  optional HTTP fallback for durable candidate delivery

GET /internal/screeners/{id}/qualified-candidates
  one-time versioned snapshot used when a one-shot deployment is armed

Redis: screener.candidate.qualified
Redis: strategy_spec.runtime
```

不复用旧的 `/internal/spec/deployments/from-screener-event` 作为自动 one-shot 主路径。该接口仍可服务“用户选中一个已知 Symbol 后手动创建普通 Deployment”的兼容场景。

## 13. 开发阶段计划（后续，不在本轮实现）

### Phase A：契约与迁移

- schema migration 与兼容默认值；
- Deployment create/update/start DTO；
- one-shot 状态机纯函数与数据库约束；
- ordinary Deployment 回归测试。

提交边界：仅模型、迁移、仓储和契约，不接自动启动。

### Phase B：候选稳定顺序与交付

- Screeners candidate identity、qualified time、selection rank；
- 当前合格候选的版本化快照；
- durable qualified event；
- Strategy Spec delivery ledger 与原子 claim；
- 重复、乱序、并发测试。

提交边界：可以领取并保存 Symbol，但不启动策略。

### Phase C：延迟绑定与自动启动

- Symbol assignment 后构造 subscriptions/runtime/risk projection；
- start gate 与同 Symbol 重试；
- Paper-only、duplicate、capacity guards；
- crash recovery。

提交边界：能够从等待态启动到 `WAITING_FOR_ENTRY`。

### Phase D：单次交易完成

- Deployment 级 position projection；
- `WAITING_FOR_ENTRY → IN_POSITION → COMPLETING → COMPLETED`；
- working order 清理；
- 自动 stop、通知、审计和恢复异常。

提交边界：Paper 环境完成一次真实开仓/平仓闭环。

### Phase E：前端

- Screener 详情“增加自动化”弹窗；
- Deployment 列表/详情 one-shot 状态；
- mobile 简化状态；
- 禁用非法 Start/Update Symbol 操作。

## 14. 验收标准

1. 创建 `SCREENER_ONE_SHOT` 时数据库中没有 Symbol，状态为 `WAITING_FOR_SYMBOL`。
2. 用户直接 Start 返回稳定 409，不启动订阅或策略。
3. 两个候选并发到达时只领取一个，Symbol 落库后不可修改。
4. Redis 重复事件不会二次领取或二次启动。
5. 启动失败重试仍使用同一个 Symbol。
6. 从未开仓不能标记完成。
7. 开仓后部分平仓不能停止。
8. 开仓后净持仓归零且无 working orders 时自动停止一次。
9. 崩溃发生在领取、启动、开仓或平仓任一点，重启后均能从持久化状态恢复。
10. 普通 `FIXED_SYMBOL` Deployment 行为、API 和历史数据不受影响。
11. armed 时会先选择当前有效候选列表中的第一名；列表为空才等待后续候选，且全过程不轮询。
12. Screeners 页面与自动选择使用相同的稳定候选排序。
13. V1 Live 环境创建或自动启动被明确阻断。

## 15. 与现有文档的关系

本设计替代旧设计中“每次 Screener event 直接自动创建一个普通固定 Symbol Deployment”的自动模式。

保留：

- 用户在结果中选择 Symbol，手动创建普通 Deployment；
- 浏览器/Telegram 通知；
- Screeners 结果不是交易 Signal；
- Strategy、Risk、Orders 的既有门禁。

废弃为自动主路径：

- `ActionDefinition.mode = AUTO_PAPER` 直接按事件创建普通 Deployment；
- 运行中修改普通 Deployment Symbol；
- 父级 Deployment 管理多个子 Deployment。
