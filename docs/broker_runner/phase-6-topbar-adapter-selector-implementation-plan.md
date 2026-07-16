# Phase 6 顶部栏 Broker Adapter Selector 最终实施方案

> 状态：`IMPLEMENTED_AWAITING_DEFAULT_OFF_WATCHDOG_RESTART`
> 日期：2026-07-16
> 前置条件：Phase 5 控制面已完成首次 `alpaca_paper → ibkr_paper` 真实切换验证
> 开发门禁：第 16 节审核结论全部人工确认后才允许修改生产代码
> 审批记录：2026-07-16，Phase 5 验收通过；第 16 节 12 项结论全部确认。授权本地源码开发、自动测试、accessibility/browser 联调、watchdog frontend allowlist 和默认关闭部署；首次 UI 启用、首次 UI 真实切换、Public 安装器、远程 push、package/release 与生产 provider 激活仍未授权。

## 1. 背景与当前代码结论

当前主程序已经具备后端受控切换能力，但顶部栏仍是不可点击 badge：

- `GET /runtime/broker-adapters` 提供脱敏 profile、active profile、当前 operation 和 gate；
- `POST /runtime/broker-adapters/{adapter_id}/activate` 使用幂等键启动后端状态机；
- 后端主动发布 `broker.adapter.switch.*` 与 `broker.adapter.changed` WebSocket 事件；
- Orders、Legacy Strategy、Strategy Spec 的真实副作用由后端 gate 阻断；
- `TopBar.tsx` 仍按 IB/Sim 条件分支设置颜色，未使用 profile registry；
- `AppRealtimeBootstrap.tsx` 已统一维护主 WebSocket，可直接增加 topic，禁止新建轮询连接；
- `ToastCenter` 已位于页面右上角并支持 success/info/warning/error；
- 当前 active adapter 是 `ibkr_paper`；Alpaca Paper 仍有 TSLA 1 股历史仓位，该跨 broker 仓位不属于 Phase 6 UI 的管理范围。

Phase 6 只把既有后端控制面安全地暴露为用户交互，不把交易规则迁移到前端。

## 2. 阶段目标

1. 将顶部栏不可点击 Adapter badge 改为通用、可访问的 Adapter Selector；
2. 显示 active adapter、environment、连接/切换状态和脱敏 profile 可用性；
3. 用户确认后调用后端 activate API，使用稳定幂等键防止重复重启；
4. 切换进度和终态由 WebSocket 主动推送，前端不轮询 operation；
5. blocked 等普通业务拒绝使用 warning/info toast，网络和 5xx 使用 error toast；
6. desktop、窄屏和键盘/屏幕阅读器均可完成选择和确认；
7. 默认关闭部署，UI 首次启用和首次 UI 真实切换另行审核。

## 3. 非目标与禁止范围

- 不修改 Broker SDK、adapter protocol、Orders schema 或 adapter vendor 实现；
- 不修改 Phase 5 风控 blocker、selection CAS、watchdog 编排或 rollback 语义；
- 不在 UI 提供 `allow_current_positions`、position override、recover、清 gate 或 force switch；
- 不自动撤单、平仓、停止策略或 deployment；
- 不在前端计算“是否安全切换”，只展示后端 profile projection 和 blocker；
- 不为 Alpaca、IBKR、Sim 编写各自业务分支；样式只按 environment/status 映射；
- 不实现 Public 安装器、凭据录入、package 安装或 provider 激活（Phase 7）；
- 不解决 previous broker 遗留仓位的跨 broker 聚合；
- 不增加资产类别或期权/crypto 逻辑；
- 不通过 interval、定时 fetch 或 WebSocket 请求轮询更新 operation。

## 4. 用户交互设计

### 4.1 顶部按钮

按钮显示：

```text
[IBKR Paper] [PAPER] [Connected]
```

- active profile label 来自后端 `display_name`；
- environment 使用 `SIMULATED/PAPER/LIVE` 通用样式；
- `switching` 时显示进度文本并禁用再次打开；
- WebSocket 断开不把 active adapter 猜成 unavailable，只显示状态同步中；
- UI feature flag 关闭或控制面 404 时保留现有只读 badge。

### 4.2 Profile 菜单

- 保持后端返回顺序，不在浏览器排序；
- 当前 profile 显示 selected 并禁止重复选择；
- enabled/installed/configured 任一不满足时显示 disabled；
- disabled 原因只使用后端脱敏状态，不展示 entrypoint、文件路径、credential 或 account；
- Sim 与其他 adapter 使用同一数据模型；
- 多于三个 profile 时菜单内部滚动，不改变 TopBar 高度。

### 4.3 确认对话框

用户选择不同 target 后显示确认框：

- previous 与 target；
- 明确提示后端会检查挂单、partial fill、持仓、运行策略和 deployment；
- 明确提示切换期间新订单和新策略启动被暂停；
- 不提供跳过检查选项；
- Confirm 时创建一个幂等键；按钮连击只复用该 key，不生成第二个 operation；
- 网络结果不确定时“重试同一请求”复用原 key。

### 4.4 状态和 toast

| 后端状态 | UI | Toast |
| --- | --- | --- |
| gating/validating | 禁用 selector，显示 checking | 无重复 toast |
| staging/restarting_target/verifying_target/refreshing_dependents | 显示 switching | info，单次 |
| blocked | 恢复 selector，展示 blocker 摘要 | warning，5 秒，无 debug/issue |
| completed | active 切为 target | success，5 秒 |
| failed_rolled_back | active 保持 previous | warning，5 秒 |
| failed_manual_intervention | selector 禁用，提示管理员恢复 | error，可带 operation ID，不提供 recover 按钮 |
| HTTP 409 业务拒绝 | 不改变 active | warning/info，无 debug |
| 网络、5xx、解析异常 | 保留最后可信状态 | error，可使用既有系统异常 debug/issue 能力 |

Toast 使用 `operation_id + transition_sequence + event` 去重，WebSocket 重连或重复事件不得重复提示。

## 5. 前端数据合同

新增通用类型，不使用 `sim | ib` union：

```ts
interface BrokerProfile {
  profileId: string;
  displayName: string;
  environment: string;
  enabled: boolean;
  installed: boolean;
  configured: boolean;
  configurationStatus: string;
  active: boolean;
  adapterVersion: string | null;
  protocolVersion: string | null;
  diagnosticCodes: string[];
}

interface BrokerSwitchOperation {
  operationId: string;
  previousAdapterId: string;
  targetAdapterId: string;
  status: BrokerSwitchStatus;
  transitionSequence: number;
  blockers: BrokerSwitchBlocker[];
  errorCode: string | null;
  errorMessage: string | null;
}
```

普通 UI 不映射、不保存 `authorized_overrides`、`override_reason`、credential、account ID、entrypoint 或 Docker metadata。API 返回多余字段必须忽略。

## 6. API 与幂等流程

新增 `frontend/src/services/brokerRuntimeApi.ts`：

- `fetchBrokerAdapters()`：初始/重连单次状态对账；
- `activateBrokerAdapter(adapterId, idempotencyKey)`：body 固定 `{}`，禁止 UI 发送 override；
- 解析 FastAPI string/detail-object 两种错误投影；
- 保留 HTTP status、稳定业务 code 和 request ID；
- 404 解释为 UI control plane disabled，不弹系统异常 toast；
- 409 且有业务 code 解释为普通业务拒绝；
- 5xx、网络、非 JSON 协议错误解释为系统异常。

幂等键优先 `crypto.randomUUID()`；不支持时使用不含账户信息的随机值。一次用户确认生命周期内只生成一次，直到收到后端 operation 或用户取消该次操作。

## 7. Redux 状态设计

新增独立 `brokerRuntimeSlice`，不把切换生命周期塞入 `systemSlice`：

```text
profiles
activeProfileId
operation
gateActive
availability: unknown | disabled | available | unavailable
loadStatus
activateStatus
pendingTargetId
pendingIdempotencyKey
lastAppliedSequenceByOperation
error
```

Reducer 只做协议状态投影：

- REST snapshot 覆盖 profile/current operation；
- WebSocket 事件仅在 sequence 更新时应用；
- `broker.adapter.changed` 将 active profile 设置为 target；
- terminal 后清 pending target/key，但保留 operation 供 UI 展示；
- 旧 operation 或乱序 sequence 不得覆盖新状态；
- 不根据持仓、订单或策略前端数据自行生成 blocker。

## 8. WebSocket 与断线恢复

复用 `AppRealtimeBootstrap` 和现有 managed WebSocket：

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

- 首次认证完成后执行一次 REST snapshot；
- 每次 WebSocket 真正重连成功后允许执行一次 REST reconciliation；
- reconciliation 是连接事件触发，不是定时轮询；
- topic event 直接 hydrate slice；
- `broker.adapter.changed` 后可以触发一次 `system.info` 刷新或直接由通用 profile projection 更新 TopBar，不周期刷新；
- 页面隐藏/显示、路由变化不得新增 fetch loop；
- 事件 payload 未通过 schema 校验时忽略并记录开发日志，不猜测状态。

后端必须补充 WebSocket subscribe 后的 broker runtime 初始 snapshot，或保留上述一次 REST reconciliation。实施优先选择一次 REST reconciliation，避免修改 Phase 5 事件协议；若联调证明事件存在窗口，再提交后端方案变更审核。

## 9. 组件与可访问性

建议拆分：

```text
frontend/src/components/layout/BrokerAdapterSelector.tsx
frontend/src/components/layout/BrokerAdapterSelector.module.css
frontend/src/components/modals/BrokerAdapterSwitchConfirmModal.tsx
frontend/src/components/modals/BrokerAdapterSwitchConfirmModal.module.css
```

- trigger 使用原生 `button`、`aria-haspopup="listbox"`、`aria-expanded`；
- menu 使用 listbox/option 或等价可访问语义；
- ArrowUp/ArrowDown、Home/End、Enter/Space、Escape 可用；
- 打开菜单后焦点进入当前项，关闭后回 trigger；
- Modal 复用现有 `Modal` 的焦点约束，Confirm/Cancel 文案明确；
- switching 状态通过 `aria-live="polite"` 宣告；
- failed_manual_intervention 使用 `role="alert"`；
- 颜色不是状态的唯一表达，所有状态均有文本；
- 触控目标最小 44×44px；
- 960px 以下 selector 进入 mobile menu，但 active adapter 仍在 TopBar 可见。

## 10. 修改范围

### 10.1 预计新增

```text
frontend/src/services/brokerRuntimeApi.ts
frontend/src/services/brokerRuntimeApi.test.ts
frontend/src/store/slices/brokerRuntimeSlice.ts
frontend/src/store/slices/brokerRuntimeSlice.test.ts
frontend/src/store/thunks/brokerRuntime.ts
frontend/src/components/layout/BrokerAdapterSelector.tsx
frontend/src/components/layout/BrokerAdapterSelector.module.css
frontend/src/components/layout/BrokerAdapterSelector.test.tsx
frontend/src/components/modals/BrokerAdapterSwitchConfirmModal.tsx
frontend/src/components/modals/BrokerAdapterSwitchConfirmModal.module.css
```

### 10.2 预计修改

```text
frontend/src/store/index.ts
frontend/src/components/AppRealtimeBootstrap.tsx
frontend/src/components/layout/TopBar.tsx
frontend/src/components/layout/TopBar.module.css
frontend/src/i18n/locales/en.json
frontend/src/i18n/locales/zh.json
.env.example
docker/docker-compose.yml
config/service_watchdog.env.example
config/service_watchdog.env（仅本地部署，经审核后）
docs/specification.md
docs/broker_runner/phase-6-deployment-runbook.md
docs/broker_runner/phase-6-verification-report.md（开发后生成）
```

不修改 `adapters/` submodule、Orders/Account/Risk/Strategy 业务代码、数据库 schema 或 Public 安装器。

## 11. Feature Flag 与部署边界

新增前端 build/runtime 配置：

```dotenv
VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=false
```

- 默认 false，只保留只读 badge；
- true 时仍以后端 `GET /runtime/broker-adapters` 是否可用为最终控制面状态；
- 不能因为前端 flag 开启而绕过后端 404/gate；
- `.env.example` 默认 false；
- Phase 6 默认关闭部署不执行真实 UI switch；
- 首次 UI 启用、首次 UI 发起真实 switch 分别需要人工批准。

由于项目要求所有容器启停通过 service-watchdog，Phase 6 必须先把 `frontend` 纳入 watchdog 明确 allowlist，并验证它只能操作固定 `algo-trader-frontend` 容器。不得由前端或主 API直接调用 Docker。

## 12. 并行与非并行实施流程

开发可以分为两个并行工作流，但本项目未获得多代理授权时由同一开发流程顺序实施：

### 流程 A：数据与实时状态

1. API types/error classification；
2. Redux slice/thunk/idempotency；
3. AppRealtimeBootstrap topics、事件去重、重连 reconciliation；
4. API/slice/WebSocket tests。

### 流程 B：UI 与可访问性

1. Selector、menu、confirm modal；
2. desktop/mobile CSS；
3. i18n、键盘和 screen-reader 状态；
4. component tests。

### 必须非并行的集成顺序

1. 先冻结后端 Phase 5 API/event contract；
2. A 的 state contract 通过后，B 才接入真实 state；
3. A+B 合并后运行完整 frontend check；
4. 默认关闭部署；
5. 人工批准后启用 UI；
6. 先用 Sim/无持仓场景验证 blocked 和 completed；
7. 首次真实 UI switch 再单独批准。

禁止 UI 与 API 各自维护一套状态机。

## 13. 验证方法

### 13.1 自动测试

- API mapping：0/1/多个 profile、404、409 detail object、5xx、无效 JSON；
- slice：乱序事件、重复事件、operation 切换、blocked/completed/rollback/manual；
- idempotency：双击、超时重试、同 target 重用 key；
- component：当前项、不可配置项、切换中、disabled control plane；
- toast：业务失败 warning/info，系统异常 error，默认 5 秒；
- accessibility：role/name、焦点回归、键盘导航、aria-live；
- WebSocket：订阅全部 topic，断线重连只做一次 reconciliation；
- 静态检查：禁止 `setInterval`、递归 timeout fetch 和 operation GET polling。

执行：

```text
./scripts/run/frontend.sh check
```

并运行新增 Vitest 定向测试。若现有全量测试存在无关失败，必须在验证报告中逐项披露，不能记为通过。

### 13.2 后端与浏览器联调

- backend switch API enabled、UI flag disabled：仍为只读 badge；
- UI enabled、backend disabled：降级为只读 badge，不弹 error toast；
- active only：当前项正确且不可重复选择；
- unconfigured profile：显示但不可激活，不泄露原因细节；
- blocker：后端返回 blocked，warning toast，无重启；
- success：事件顺序与 UI 一致，active profile 更新；
- failed_rolled_back：显示 previous active；
- failed_manual_intervention：禁用 selector，不出现 recover/clear gate；
- WebSocket 中断：无轮询；恢复连接后单次 REST 对账；
- desktop 1440/1024、mobile 390px；
- 键盘和屏幕阅读器人工检查。

真实切换必须在无挂单、无 partial fill、无运行策略、无 deployment、双方无持仓的默认安全路径执行；Phase 5 的 current-position 维护例外不作为 Phase 6 UI 验收手段。

## 14. 风险与控制

| 风险 | 控制 |
| --- | --- |
| 双击触发两个 restart | 单次确认生成稳定 idempotency key、按钮禁用、后端幂等 |
| WebSocket 乱序覆盖终态 | operation ID + transition sequence 单调应用 |
| 断线后 UI 卡在 switching | 重连事件触发一次 REST reconciliation，不轮询 |
| 前端误判安全条件 | blocker 和 selectable projection 以后端为准 |
| 普通 blocker 被当系统 bug | 409/blocked 使用 warning/info，不带 debug/issue |
| 5xx 被弱化 | 网络/5xx/协议错误使用 error toast |
| 未配置 adapter 泄密 | 只显示脱敏 configuration status/diagnostic code |
| 暴露 position override | 普通 UI contract 丢弃 override 字段且不发送 override body |
| mobile 菜单无法操作 | 44px target、焦点管理、真实 390px 验证 |
| 前端直接重启容器 | 只调用 activate API；容器重启只由 watchdog 后端编排 |
| 前端部署违反容器控制边界 | 先把固定 frontend service 加入 watchdog allowlist |
| Alpaca 遗留 TSLA 被误认为 IB 持仓 | TopBar 不做跨 broker 持仓聚合，运行文档明确人工责任 |

## 15. 阶段产物、退出条件与后续阶段

Phase 6 完成必须产生：

- 本文批准后的实现；
- `phase-6-deployment-runbook.md` 最终版；
- `phase-6-verification-report.md`；
- API/store/component/WebSocket 测试；
- desktop/mobile/keyboard 人工验证证据；
- 默认关闭部署证据；
- 首次 UI 启用和真实 UI switch 的独立审批记录。

退出条件：

1. UI 只通过主 API 与主 WebSocket 工作；
2. active/switching/blocked/rollback/manual 状态与后端一致；
3. 无 polling、无前端业务 blocker、无 override/recover UI；
4. toast、i18n、accessibility 和 mobile 验证通过；
5. frontend 容器重启只通过 watchdog；
6. Phase 5 后端回归通过；
7. 用户人工验收 Phase 6 后，才进入 Phase 7 Public 多 Adapter 安装器。

## 16. 开发前人工审核结论（12 项）

以下 12 项必须全部确认：

1. Phase 6 只实现主程序顶部栏 selector、confirm modal、Redux/API/WebSocket 状态，不修改 Public 安装器或资产类型；
2. 前端不实现挂单、持仓、策略、deployment 等 blocker，只展示后端结果；
3. 普通 UI 不提供 position override、recover、clear gate 或 force switch；
4. 切换进度只由 WebSocket 推送，禁止 operation polling；首次加载和 WebSocket 重连只允许各一次 REST reconciliation；
5. activate 使用单次确认生命周期内稳定的 idempotency key，超时重试复用同一 key；
6. blocked/409 使用 warning/info toast，网络/5xx/协议错误使用 error toast，默认 5 秒；
7. profile 不在前端排序，disabled/active 状态只依据后端脱敏 projection；
8. selector 必须完成 desktop/mobile、键盘、焦点、aria-live 和屏幕阅读器验证；
9. `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED` 默认 false，默认关闭部署不发起 UI 真实切换；
10. frontend 纳入 service-watchdog 固定 allowlist 后，才允许部署重启；禁止前端和主 API直接操作 Docker；
11. adapters 远程 push、package/release、Public 安装器、生产 provider 激活均不在 Phase 6 授权范围；
12. Phase 6 开发、默认关闭部署、首次 UI 启用和首次 UI 真实切换是分离审批点，批准本文只授权明确写出的阶段。

批准建议用语：

> 验收 Phase 5，通过；批准 Phase 6 开发，并确认 Phase 6 最终实施方案第 16 节的 12 项审核结论；允许本地源码开发、自动测试、前端 accessibility/browser 联调、watchdog frontend allowlist 和默认关闭部署，但首次 UI 功能启用、首次 UI 真实 adapter switch、Public 安装器、远程 push、package/release 和生产 provider 激活仍需分别单独批准。
