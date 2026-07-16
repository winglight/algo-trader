# Phase 6 顶部栏 Broker Adapter Selector 验证报告

> 状态：`UI_ENABLED_SUCCESSFUL_SWITCH_VERIFIED`
> 日期：2026-07-16
> 当前 adapter：`sim`

## 1. 验证结论

首次 UI 功能启用已完成。首次请求在 Strategy Spec deployment 运行时被正确阻断；人工停止策略后，使用新的 UI 操作和 idempotency key 成功完成 `ibkr_paper → sim`：

- operation：`bsw_39c71e0f313c4d6080ee07b61e06d846`；
- request：`ibkr_paper → sim`；
- terminal status：`completed`；
- blockers：空；
- `authorized_overrides=[]`，没有使用 position override 或其他绕过；
- active profile、Redis selection、Runner identity 与页面 selector 均为 `sim`；
- gate=false。

本轮完整验证了“真实 UI 请求、安全预检、依赖服务刷新、成功终态推送、页面刷新后 reconciliation 和 gate 释放”链路。

## 2. 本轮修复

首次启用和浏览器联调发现并修复了四个 Phase 6 问题：

1. frontend 容器 restart 不会重新注入 Compose 创建时的环境变量。`scripts/run/frontend.sh serve` 现在从根 `.env` 读取并严格校验 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true|false`，构建时加载开关；
2. TopBar 曾要求旧只读 adapter 信息先到达才挂载 selector，导致已启用 UI 仍不可见。现改为非 binding-only 模式直接挂载，由 selector 自己完成 runtime reconciliation；
3. 主 API WebSocket allowlist 缺少 8 个 switch lifecycle topics 和 `broker.adapter.changed`。补齐后 blocked terminal 可实时结束“切换中”，无需轮询；
4. 启用 selector 后 1024px 顶栏出现横向溢出。移动 action breakpoint 调整为 1100px 后，1024px 与 1440px 均无溢出。

## 3. 自动验证

| 范围 | 结果 |
| --- | --- |
| Phase 6 API/event/slice/component 定向脚本 | PASS，4 个脚本、36 个断言 |
| frontend production build | PASS，413 modules transformed |
| Broker switch store/orchestrator/orders gate + WebSocket 基础回归 | PASS，14 passed |
| Shell syntax、Python compile、root/frontend diff check | PASS |
| 静态 polling/override 扫描 | PASS |

定向测试覆盖 profile 顺序、字段脱敏、activate 空 body、幂等键、blocked/404/500/网络错误、事件乱序、rollback/manual intervention、可选规则和全部 switch topics。普通 UI 不发送 override，也不推导 blocker。

根据本轮人工指令，与 Phase 6 无关的全量前端既有测试基线错误不纳入本次阻断条件，也未继续扩大修复范围。

## 4. UI、响应式与可访问性验证

| 项目 | 结果 |
| --- | --- |
| 顶栏 selector | 显示 `IBKR Paper Adapter / PAPER / 已连接` |
| profile 顺序 | 与后端一致：Sim、IBKR Paper、Alpaca Paper；前端未排序 |
| 确认框 | 安全文案、确认/取消正常；取消后焦点回到 trigger |
| 键盘 | ArrowDown 打开并移动 option 焦点；Escape 关闭并恢复 trigger 焦点 |
| 390×844 | selector 可见且可操作；页面仍有既有 77px 总体横向溢出 |
| 1024×900 | selector 可见，无 body/header 横向溢出 |
| 1440×900 | selector 可见，无 body/header 横向溢出 |
| WebSocket | blocked 和 completed terminal 均能自动从“切换中”恢复为“已连接”，未轮询 operation |

390px 的总体顶栏溢出在 selector 默认关闭验证时已经存在，不由本次 selector 启用引入；按人工指令，本轮不继续处理该无关基线问题。

## 5. 首次真实 UI 切换证据

页面从 `ibkr_paper` 选择 `sim` 并确认后，UI 发送正常 activate 请求：

- 使用新的 `Idempotency-Key`；
- body 固定为空对象；
- 不包含 credential、account、maintenance override 或 Docker metadata；
- UI 不提供 force、recover、clear gate 或停止策略入口。

停止 Strategy Spec deployment 后，新的后端 operation 进入 terminal `completed`。最终只读快照为：

```text
active_profile_id=sim
switch.operation_id=bsw_39c71e0f313c4d6080ee07b61e06d846
switch.status=completed
switch.target_adapter_id=sim
switch.blockers=[]
switch.authorized_overrides=[]
gate_active=false
```

实时事件后页面显示 `Sim Adapter / SIMULATED / 已连接`，没有停留在“切换中”；刷新页面执行 REST reconciliation 后显示 `Simulated Broker Adapter / SIMULATED / Connected`，身份仍为 `sim`。浏览器 console 无 warning/error。

## 6. 服务健康与一致性

2026-07-16T05:54Z 成功切换后采集结果：

- API、Account、Orders、Market Data、Risk、Strategy、Simulation、Strategy Spec：HTTP 200 / status ok；
- Market Data：provider/indexer/IB/streams 均为 true，stale stream=0；
- Broker Runner `/healthz`：ok；`/readyz`：ready、adapter=`sim`、connected=true；
- Runner manifest：adapter_id=`sim`，environment=`SIMULATED`；
- API Redis、database、queues、Redis pub/sub forwarder 均健康；
- UI WebSocket 显示已连接；
- active profile、Redis selection、selector 与 Runner manifest 一致。

所有 frontend/API 重启均通过 service-watchdog HTTP action 完成，没有由业务容器直接调用 Docker API/CLI。

## 7. 审批边界

- 首次 UI 功能启用：已执行；
- 首次 UI 真实 switch：已执行并 completed；此前 blocked 路径也已验证；
- Strategy Spec deployment：由人工停止后继续验证，Codex 未强制停止；
- override/recover/clear gate：未执行；
- Public 安装器：未修改；
- adapters 远程 push、package/release、生产 provider 激活：未执行；
- UI 开关当前保持 true；
- active adapter 当前为 `sim`。
