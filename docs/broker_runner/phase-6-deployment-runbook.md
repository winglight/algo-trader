# Phase 6 顶部栏 Broker Adapter Selector 部署与运行手册

> 状态：`UI_ENABLED_SUCCESSFUL_SWITCH_VERIFIED`
> 日期：2026-07-16
> UI 源码与默认关闭配置已完成；watchdog 已加载固定 frontend allowlist，并完成默认关闭 restart

## 1. 默认关闭配置

```dotenv
VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=false
```

后端开关仍独立控制：

```dotenv
BROKER_ADAPTER_SWITCH_ENABLED=true|false
BROKER_ADAPTER_SWITCH_GATE_ENABLED=true|false
BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED=false
```

普通 UI 永远不得启用或发送 position override。UI flag 开启但后端 API 返回 404 时，顶部栏必须回到只读 badge。

## 2. 开发前检查

1. Phase 5 current operation 为 terminal，gate=false；
2. Runner ready/manifest/profile identity 一致；
3. 保存当前 active profile 作为部署前证据；
4. 确认没有进行中的 adapter switch；
5. 确认 `.env.example` 的 UI flag 默认 false；
6. 确认 `frontend` watchdog allowlist 只绑定固定容器 `algo-trader-frontend`；
7. 不修改 Redis selection，不调用 activate/recover。

## 3. 自动验证

```text
./scripts/run/frontend.sh check
```

必须另外运行 Phase 6 API、slice、component、WebSocket 定向测试，并检查：

- 无 operation polling；
- 无 `allow_current_positions` UI request；
- 无前端 blocker 推导；
- 409/blocked 与 5xx toast 分类正确；
- idempotency key 在不确定重试时复用；
- WebSocket event sequence 去重；
- desktop/mobile/keyboard 可访问性。

## 4. 默认关闭部署

1. 保持 UI flag=false；
2. 通过 service-watchdog restart action 重启 `frontend`；
3. 不使用 Docker CLI/Compose 直接重启前端；
4. 打开主页面，确认现有只读 adapter badge 正常；
5. 确认没有调用 activate、selection 未变化、gate=false；
6. 确认其他下单、策略和页面行为无回归。

如果 watchdog 尚未包含 frontend，必须先部署并验证固定 allowlist；未完成前不得重启前端。

## 5. 首次 UI 启用（需单独批准）

1. 重新采集 active profile、gate、operation 和服务健康；
2. 设置 UI flag=true；
3. 只通过 watchdog 重启 frontend；
4. 验证 selector 列表与 `GET /runtime/broker-adapters` 一致；
5. 只浏览菜单和打开/取消确认框，不提交真实切换；
6. 验证 390px、1024px、1440px、键盘和屏幕阅读器；
7. 验证 backend disabled 时只读降级且无 error toast。

## 6. 首次 UI 真实切换（需再次单独批准）

操作当时必须重新确认：

- current/target 无挂单和 partial fill；
- current/target/Account 无持仓；
- Legacy Strategy 与 Strategy Spec deployment 无运行实例；
- Risk、Orders、Account、Strategy、Strategy Spec、Runner 健康；
- target validate=true；
- gate=false、无 non-terminal operation；
- position override=false。

从 UI 选择 target，检查确认框后提交一次。验证：

- POST 携带唯一 Idempotency-Key，body 不含 override；
- UI 经 WebSocket 展示状态序列；
- terminal=completed；
- active profile、Runner manifest/ready 和 selector 一致；
- gate=false；
- 依赖服务健康；
- 没有 interval/GET operation polling。

## 7. Blocked 与失败处理

### blocked

- selection 不变；
- UI warning toast；
- 不允许 UI 强制继续；
- 处理业务 blocker 后新建用户操作和新 idempotency key。

### failed_rolled_back

- UI 显示 previous active；
- warning toast；
- 核对 Runner identity 与 gate=false。

### failed_manual_intervention

- UI selector 保持禁用；
- error toast/持续状态可显示 operation ID；
- UI 不提供 recover 或清 gate；
- 按 Phase 5 runbook 由管理员取得独立批准后恢复。

## 8. WebSocket 中断

- 切换过程中不得改为轮询；
- UI 保留最后可信 operation 并显示同步中；
- managed WebSocket 重连成功后只执行一次 REST reconciliation；
- reconciliation 若返回 terminal，按 sequence 去重后更新；
- reconciliation 失败为系统异常，但不得猜测 completed/rollback。

## 9. 回退

### 仅 UI 回退

1. 设置 UI flag=false；
2. 通过 watchdog 重启 frontend；
3. 回到只读 badge；
4. 不修改后端 selection、operation 或 gate。

### 后端 operation 失败

不得用 UI 部署回退代替 Phase 5 rollback/recovery。严格执行 Phase 5 runbook。

## 10. 日志与证据

保存：

- 前端 build/check 与定向测试结果；
- UI flag 前后值；
- watchdog frontend restart response；
- 部署前后 active profile；
- WebSocket event sequence（不含 credential/account）；
- operation ID、terminal status 和 blocker code；
- desktop/mobile/keyboard 验证截图或记录；
- 浏览器 Network 中不存在 operation polling 的证据。

## 11. 已知运行约束

- Alpaca Paper 的 TSLA 1 股是在 previous broker 的遗留仓位；IBKR active 时系统不会管理它；
- Phase 6 UI 不展示跨 broker 聚合持仓，也不提供遗留仓位清理按钮；
- 若要处理该仓位，应直接在 Alpaca 平仓或按 Phase 5 安全条件切回 Alpaca；
- Public 多 Adapter 安装和凭据配置仍属于 Phase 7。

## 12. 完成后文档

开发完成后必须把本文状态改为实际部署状态，并生成：

```text
docs/broker_runner/phase-6-verification-report.md
```

报告必须列出真实测试数量、已知失败、部署开关、watchdog 证据、是否启用 UI、是否执行真实 UI switch，以及所有未授权操作。

## 13. 2026-07-16 实际执行记录

- `.env.example` 保持默认 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=false`；本地 `.env` 已获批准设置为 true；
- `config/service_watchdog.env` 与 example 已加入固定 `frontend → algo-trader-frontend` target；
- `POST /watchdog/actions/services/frontend/restart` 首次返回 404，普通 Docker restart 后仍为 404；原因是 restart 不会重新注入 Compose `env_file`；
- 仅使用 `docker compose ... up -d --no-deps --force-recreate service-watchdog` 重建控制面容器，没有直接重启业务容器，也未使用 restart-all；
- 重建后确认 allowlist 为固定 `frontend → algo-trader-frontend`，watchdog frontend restart 返回 HTTP 200、`completed`；
- frontend serve 会在构建前从根 `.env` 加载并校验 UI flag，解决普通 restart 不重新注入 Compose 环境的问题；
- 当前浏览器 390/1024/1440px 均显示可交互 selector；1024/1440 无顶部栏溢出，390px selector 可操作但仍有既有页面横向溢出；
- 菜单顺序、确认/取消、键盘 ArrowDown/Escape、焦点恢复均通过；
- 主 API 已加入完整 broker switch WebSocket allowlist；blocked terminal 能实时结束“切换中”，没有 operation polling；
- 已从 UI 提交 `ibkr_paper → sim` 真实请求，operation `bsw_241565e5abce4a4cbab6b047b3ff3835` 被 `broker_switch_deployment_running` 安全阻断；
- 人工停止 Strategy Spec deployment 后，使用新的 UI 操作和 idempotency key 再次提交 `ibkr_paper → sim`；
- operation `bsw_39c71e0f313c4d6080ee07b61e06d846` 最终为 `completed`，blockers 为空、未使用 override；
- selection、Runner identity 和页面 selector 均为 `sim`，gate=false；API、Account、Orders、Market Data、Risk、Strategy、Strategy Spec 和 Runner 健康检查全部通过；
- WebSocket 成功终态和页面刷新后的 REST reconciliation 均通过，浏览器无 warning/error。
