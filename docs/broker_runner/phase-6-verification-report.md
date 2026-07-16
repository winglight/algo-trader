# Phase 6 顶部栏 Broker Adapter Selector 验证报告

> 状态：`DEFAULT_OFF_DEPLOYED_FULL_FRONTEND_BASELINE_REPAIR_IN_PROGRESS`
> 日期：2026-07-16
> 未执行：首次 UI 功能启用、UI 真实 adapter switch、Public 安装器、远程 push、package/release、生产 provider 激活

## 1. 实现结论

已完成主程序顶部栏通用 adapter selector、确认弹窗、Broker Runtime API、独立 Redux slice/thunk、主 WebSocket 事件投影、i18n、响应式样式和默认关闭配置。实现保持 Phase 5 后端为唯一安全决策方与 selection writer：

- profile 不在前端排序；
- activate body 固定 `{}`，只携带稳定 `Idempotency-Key`；
- 前端映射主动丢弃 credential、account、maintenance override 与 Docker metadata；
- 不计算挂单、持仓、策略或 deployment blocker；
- 不提供 override、recover、clear gate 或 force switch；
- 首次连接/真实重连单次 REST reconciliation，进度仅由 WebSocket 推送；
- 409/blocked 为普通业务提示，网络/5xx/协议异常为系统提示；
- terminal operation 按 operation ID、createdAt 与 transition sequence 防止乱序覆盖；
- manual intervention 保持 selector 禁用并通过 `role="alert"` 宣告；
- 确认框具备初始焦点、Tab 约束和关闭后焦点回归。

## 2. 自动验证

| 范围 | 结果 |
| --- | --- |
| Phase 6 API/event/slice/component 定向脚本 | PASS，4 个脚本、36 个断言 |
| `./scripts/run/frontend.sh lint` | PASS，0 warning |
| `./scripts/run/frontend.sh build` | PASS，413 modules transformed |
| Phase 5 store/orchestrator/orders gate 回归（py311） | 13 passed |
| 静态 polling/override 扫描 | PASS；仅菜单焦点调度使用一次 `setTimeout(0)`，无 fetch/polling |

定向 API 覆盖 profile 顺序、空 profile、字段脱敏、activate 空 body、幂等键、409、404、500、无效 JSON 与网络错误。Slice 覆盖乱序、completed、rollback、manual intervention 与旧 operation。事件测试锁定全部 9 个 Phase 5 topic。组件行为测试覆盖 active/configured/installed/enabled 可选规则。

第一次 Phase 5 回归命令误用了宿主 Python 3.9，因 `enum.StrEnum` 不存在而在 collection 阶段中止；切换到仓库规定的 `conda py311` 后同一测试集合 13 项全部通过。

## 3. 全量前端测试基线修复状态

最初发现的 6 个 `OrderItem` fixture 缺少必填 `adapterId` 问题已经修复：

- `OrderSummaryCard.test.tsx`；
- `MarketMonitorPanel.test.tsx`；
- `OrdersPanel.test.tsx`；
- `pnlCalendarApi.test.ts`；
- `ordersSlice.test.ts`；
- `initializeDashboard.test.ts`。

同时已修复旧 test script 只运行硬编码文件列表的问题；当前 runner 会递归发现全部编译后的 `*.test.js`，并为每个测试文件提供隔离 JSDOM 进程。继续执行全量用例后又暴露出若干既有 UI fixture、异步测试并发与当前交互契约不一致的问题，修复工作尚未结束。因此本报告仍不把全量 `npm test` 记为 PASS，也不会在该基线通过前申请 Phase 6 最终验收。

## 4. 默认关闭浏览器验证

使用本地主程序 `http://127.0.0.1:5173/` 验证：

| 视口 | Adapter 结果 | Switch control | 控制台 |
| ---: | --- | --- | --- |
| 390×844 | `IBKR Paper Adapter / PAPER` 可见；顶部栏存在 63px 横向溢出，待修复 | 0 | 无 warning/error |
| 1024×900 | 同上 | 0 | 无 warning/error |
| 1440×900 | 同上 | 0 | 无 warning/error |

UI flag 始终为 false。验证未输入 credential、未点击切换、未调用 activate；浏览器默认关闭状态只暴露脱敏 adapter 描述。

## 5. 运行状态与部署证据

- watchdog collector health：HTTP 200；
- Broker Runtime：registry mode=true、active=`ibkr_paper`、最近 operation=`completed`、gate=false；
- `.env`：`VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=false`；
- `.env.example`：同样默认 false；
- compose 已把该变量传入 frontend；
- watchdog 实际配置文件与 example 已加入固定 frontend target。

首次调用仍使用创建容器时的旧环境：

```text
POST http://127.0.0.1:8110/watchdog/actions/services/frontend/restart
→ 404 service 'frontend' is not configured
```

人工执行一次普通 container restart 后仍为 404。只读检查确认：Docker restart 不会重新注入 Compose `env_file`，容器中的 `SERVICE_WATCHDOG_SERVICES` 仍是创建时的旧值。随后仅以 Compose `--no-deps --force-recreate` 重建 `service-watchdog` 控制面容器，没有直接重启任何业务容器；重建后的环境已确认只把 `frontend` 绑定到固定 `algo-trader-frontend`。

之后由 watchdog 执行默认关闭部署：

```text
POST http://127.0.0.1:8110/watchdog/actions/services/frontend/restart
→ 200 status=completed, succeeded=true, mode=docker
→ command=[watchdog, docker, restart, algo-trader-frontend]
```

部署后 collector、主 API 和 frontend 均可达；Broker Runtime 保持 active=`ibkr_paper`、最近 operation=`completed`、gate=false。浏览器确认 badge 是不可交互的 `SPAN`，adapter switch button 数量为 0，控制台无 warning/error。

## 6. 审批边界结论

- UI 功能启用：未执行；
- UI 真实 switch：未执行；
- Public 安装器：未修改；
- adapters 仓库：未修改、未 push、未发布；
- package/release：未执行；
- production provider activation：未执行；
- selection：仍为 `ibkr_paper`；
- position override：保持 false。

Phase 6 默认关闭部署已完成。全量前端测试基线和 390px 顶部栏横向溢出仍需修复；完成前不申请 Phase 6 最终人工验收，也不进入首次 UI 启用。
