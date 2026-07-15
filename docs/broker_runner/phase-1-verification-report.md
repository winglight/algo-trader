# Phase 1 验证报告

> 状态：`READY_FOR_FINAL_ACCEPTANCE`
> 验证日期：2026-07-15  
> 分支：`alpaca_adapter`

## 1. 实施结果

- 新增可独立迁出的 `packages/broker-sdk`，package `1.0.0`、protocol `1.0`。
- Sim/IBKR manifest 显式声明版本和 capability；Runner 校验 protocol major 及事件/结果 adapter identity。
- Orders/fills 初始化 schema、model、repository、service、API、调用方和前端已硬切换为 adapter-scoped 字段。
- 通用 DTO 的 native order/execution ID 为不透明字符串；IB 数字转换仅位于 IB adapter 边界。
- `position_effect` 是唯一通用开平语义；共享 DTO/API/前端移除了 IB open/close 字段。
- repository startup 执行 schema invariant，混合旧/新 schema fail-closed。
- 新增 watchdog maintenance acquire/status/release、原子状态写入、TTL 到期不恢复、维护期间自动重启抑制和依赖顺序恢复。
- 新增破坏性 reset 状态机；无确认时只 dry-run，不迁移历史数据。

## 2. 已通过验证

| 验证项 | 结果 |
| --- | --- |
| Broker Runner contract baseline | `31 passed` |
| Orders focused suite | `144 passed` |
| SDK + maintenance + watchdog modes | `73 passed` |
| Phase 1 组合 focused suite（最终） | `266 passed` |
| 部署后 focused suite（含 IB 实盘验收修复） | `282` 项收集并全部通过 |
| Audit Orders sync/reconcile | `2 passed` |
| Strategy Spec 本阶段修改点 | `1 passed` |
| 前端 lint + production build | 通过，Vite `405 modules transformed` |
| Python compileall | 通过（SDK/src/tests focused） |
| SDK sdist + wheel | `algo_trader_broker_sdk-1.0.0.tar.gz` 与 `algo_trader_broker_sdk-1.0.0-py3-none-any.whl` 均构建成功 |
| clean venv wheel import | `1.0.0`，导入路径位于独立 venv site-packages |

SDK/维护测试覆盖：UUID ID、metadata 顶层/schema/大小/secret denylist、capability fail-closed、protocol major、reset confirmation/database guard、维护租约持久化、重启抑制、schema proof 和恢复顺序。

## 3. 静态检查

共享 DTO、Orders API、server API、前端与两份初始化 SQL 不再读写旧字段。`src/orders/repository.py` 仍以字符串集合列出旧列名，唯一用途是 startup schema invariant 主动拒绝混合 schema；这不是兼容路径、数据读取或 alias。

IB vendor wrapper 内允许保留 IB SDK 自身的 `orderId/permId/openClose/execId`，但映射离开 `src/broker_adapters/ibkr_paper` 后统一为 SDK 字段。

## 4. 真实部署记录（2026-07-15）

- reset run ID：`phase1-20260715T030046Z`。
- 部署前 schema 备份：`logs/backups/phase1-20260715T030046Z-schema.sql`（约 97 KB）。
- 部署前全库备份：`logs/backups/phase1-20260715T030046Z-full.sql`（约 2.1 GB）。
- watchdog 在线证据：broker open orders `0`、非零持仓 `0`、enabled traditional strategies `0`、running Spec deployments `0`。
- 经人工批准使用一次性离线 Orders 恢复预检；watchdog 确认 Orders 容器停止、Phase 0 schema 完整、active orders `0`。部署后已把该开关恢复为 `0`。
- reset 成功删除历史 orders/fills 及关联引用，旧 IB/exec 字段和索引已删除，adapter-scoped 字段与四个目标索引复核通过。
- watchdog 按 `broker-runner -> orders -> account -> risk -> strategy-spec -> strategy` 恢复，maintenance 最终状态为 `released`。
- 最终 Broker Runner `ready` 且连接 `ibkr_paper`；六个服务的现有 health/ready 接口通过，Broker open orders `[]`，MNQ position `0`。
- 自动策略未恢复；部署前运行的 Strategy Spec deployment `11`、`8` 保持 `stopped`。
- 用户在部署前手工停止且不属于 Phase 1 六服务维护集合的 backend/frontend、market-data、simulation、audit 容器未由本阶段擅自恢复。

真实 Paper 验收创建了本地订单 `7933`、`7934`、`7935`。三笔均未成交，最终使用 IBKR Paper global cancel 清理，Broker open orders 与持仓均为零。验收暴露并修复了：

1. 容器 managed-service 未包含 Broker SDK runtime path；
2. IB 初始空/`Inactive` ACK 和事件被过早当作终态；
3. 当前 `ib_async` 没有 `cancelOrderById`，取消必须定位真实 open-trade Order 对象，并在返回成功前持续确认订单消失。

上述第一轮修复已通过新增及相关 focused tests，但 2026-07-15 第二次真实 Paper 验收再次复现“接口返回 `ok`、订单仍存在”。根因是 `IBAsyncClient.cancel_order()` 把 async cancellation operation 错误交给同步 `_run_with_ib()`：同步 executor 返回 coroutine 对象但未执行取消；原测试也错误 mock 同步入口，因而掩盖缺陷。实现已改为 `_run_with_ib_async()`，两条取消测试同步改为 mock async runner，相关 IB client/adapter focused suite为 `29 passed`。

修复通过 watchdog HTTP action 重启 Broker Runner 后，真实验收结果如下：

1. 提交两笔 MNQU6 BUY DAY LMT：adapter order `17786`（perm ref `2141796223`）与 `17788`（perm ref `2141796224`），均确认 `Submitted`、remaining `1`；
2. 精确取消 `17786`，接口耗时 `2.488s`，随后 Broker open orders 只剩 `17788` 且仍为 `Submitted`；
3. 精确取消 `17788`，接口耗时 `2.463s`；
4. 最终 Broker open orders `[]`，MNQU6 position `0`；
5. 全部 Strategy Spec deployments 为 `stopped`，传统 strategies 均 disabled。

第二轮开始前还发现 deployment `8` 曾被重新启动，并在 `2026-07-15T05:35:01Z` 产生 SELL execution `17769`，导致 Broker Runner 重启后刷新出 MNQU6 `-1`。该持仓与两笔 BUY 限价测试单无关，已用安全清仓单 `17780` BUY 1 MKT 归零；deployment `8` 随后通过 Strategy Spec 业务 API 停止。该事件作为验收环境偏差保留，不计入精确取消成功证据。

## 5. 未执行或仍待补充的验证

以下非阻塞项目仍可在后续独立维护窗口补充：

- 对已完成新 schema 再运行一次工具，验证 checkpoint 可检测重入；
- reset 后结构与全新 `data/algo_trader.sql` 初始化结构对比；
- IBKR Paper fill/reconnect 场景（本次已包含真实 fill 状态刷新和 Broker Runner restart，但未把它作为独立 reconnect 专项测试）。

这些动作会删除数据或改变正在运行的服务状态，因此未在没有额外运行窗口确认时擅自执行。

## 6. 基线测试说明

全量 `conda run -n py311 pytest -q --maxfail=50` 在 collection 阶段被 3 个既有 `src.strategy_service.config` import error 阻断：`test_generate_strategy_env.py`、`test_strategy_service_risk_recovery.py`、`test_strategy_service_runner_startup.py`。这些模块不在 Phase 1 修改范围，focused Phase 1 组合套件不受影响。

单独运行完整 `tests/strategy_spec_service/test_runtime_risk_gate.py` 时存在多项与本阶段无关的 workflow test monkeypatch/market-data recovery 基线失败；首个失败会污染全局 `StrategyStudioWorkflowEngine.run`，继而产生级联失败。本阶段实际修改的 cooldown fixture 已单独通过。该基线问题未通过 fallback 或扩大 Phase 1 范围修复。

## 7. 实施偏差

真实开发库部署已执行，但因为用户在 acquire 前关闭了业务容器，采用了人工明确批准的离线 Orders 恢复预检。该路径只接受完整 Phase 0 schema、停止的 Orders 容器和 active orders `0`；部署后已禁用。IBKR Paper 单笔精确取消证据现已补齐，当前为“可供最终人工验收”；只有人工明确验收 Phase 1 后才能进入 Phase 2。
