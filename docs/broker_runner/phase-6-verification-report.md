# Phase 6 顶部栏 Broker Adapter Selector 验证报告

> 状态：`UI_ENABLED_BLOCKED_SWITCH_PATH_VERIFIED`
> 日期：2026-07-16
> 当前 adapter：`ibkr_paper`

## 1. 验证结论

首次 UI 功能启用已完成。首次真实 UI 切换请求也已从页面提交，但被后端安全预检阻断，没有发生 adapter 变更：

- operation：`bsw_241565e5abce4a4cbab6b047b3ff3835`；
- request：`ibkr_paper → sim`；
- terminal status：`blocked`；
- blocker：`broker_switch_deployment_running`，source=`strategy-spec`，count=1；
- `authorized_overrides=[]`，没有使用 position override 或其他绕过；
- active profile、Redis selection 与 Runner identity 均保持 `ibkr_paper`；
- gate=false。

因此，本轮已经验证“真实 UI 请求、业务阻断、终态推送和状态保持”链路。成功切换路径尚未执行；在停止当前运行中的 Strategy Spec deployment 前，系统按设计禁止切换。本轮没有获得停止该 deployment 的授权，也没有擅自停止。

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
| WebSocket | blocked terminal 后约 1.2 秒从“切换中”恢复为“已连接”，未轮询 operation |

390px 的总体顶栏溢出在 selector 默认关闭验证时已经存在，不由本次 selector 启用引入；按人工指令，本轮不继续处理该无关基线问题。

## 5. 首次真实 UI 请求证据

页面从 `ibkr_paper` 选择 `sim` 并确认后，UI 发送正常 activate 请求：

- 使用新的 `Idempotency-Key`；
- body 固定为空对象；
- 不包含 credential、account、maintenance override 或 Docker metadata；
- UI 不提供 force、recover、clear gate 或停止策略入口。

后端 operation 进入 terminal `blocked`。最终只读快照为：

```text
active_profile_id=ibkr_paper
switch.status=blocked
switch.target_adapter_id=sim
switch.error_code=broker_switch_deployment_running
switch.blockers[0].source=strategy-spec
switch.blockers[0].details.count=1
switch.authorized_overrides=[]
gate_active=false
```

最终页面显示 `IBKR Paper Adapter / PAPER / 已连接`，没有停留在“切换中”。

## 6. 服务健康与一致性

2026-07-16T05:37Z 采集结果：

- API、Account、Orders、Market Data、Risk、Strategy、Simulation、Strategy Spec：HTTP 200 / status ok；
- Market Data：provider/indexer/IB/streams 均为 true，stale stream=0；
- Broker Runner `/healthz`：ok；`/readyz`：ready、adapter=`ibkr_paper`、connected=true；
- Runner manifest：adapter_id=`ibkr_paper`，environment=`PAPER`；
- API Redis、database、queues、Redis pub/sub forwarder 均健康；
- UI WebSocket 显示已连接；
- active profile、selector 与 Runner manifest 一致。

所有 frontend/API 重启均通过 service-watchdog HTTP action 完成，没有由业务容器直接调用 Docker API/CLI。

## 7. 审批边界

- 首次 UI 功能启用：已执行；
- 首次 UI 真实 switch 请求：已执行，安全 blocked，未发生 adapter 变更；
- 强制停止运行中的 Strategy Spec deployment：未授权、未执行；
- override/recover/clear gate：未执行；
- Public 安装器：未修改；
- adapters 远程 push、package/release、生产 provider 激活：未执行；
- UI 开关当前保持 true；
- active adapter 当前保持 `ibkr_paper`。

若需要验证 `completed` 成功路径，必须先由人工停止当前运行中的 Strategy Spec deployment，再重新执行一次新的 UI 操作；不得复用本次 idempotency key，也不得绕过 preflight。
