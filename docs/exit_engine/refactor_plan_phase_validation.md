# Exit Engine 三阶段改造计划与验证

## 阶段1：退出路径收口（已落地当前实现）
目标：停止策略本地主动退出，统一向 Risk 迁移。

实施点：
- Guardrails 不再生成退出单。
- Candle 默认关闭 base-exit。
- DOM 反向信号不再被 exit_mode 抑制；风险接管时不直接下 close 单。
- 建立 Exit Engine 状态/统计/日志 API 与页面。

验证：
- 单测：`tests/test_strategy_guardrails.py`（无合成退出单）。
- 接口验证：
  - `GET /risk/exit/summary`
  - `POST /risk/exit/settings`
- 页面验证：
  - `/exit-engine` 可维护资产 SL/TP。
  - 状态与日志可见。

## 阶段2：MVP 退出引擎
目标：实现可执行的 intent->exit 决策闭环。

实施点：
- 风控服务中引入 ExitPlan（资产级或策略级）。
- 反向信号驱动 close/reduce 决策。
- 分批止盈、止损全仓、基础追踪止损。

当前已实现（本次增量）：
- `reverse_signal/close/flatten` 等立即退出意图可直接触发 Risk 事件并下发平仓订单（复用现有 risk order pipeline）。
- 账户无仓位时，意图会被拦截并计入 `intercepted_orders/blocked_orders`，日志可在 `/risk/exit/summary` 观察。
- 策略执行器已支持“优先委托风险服务处理 close intent，失败时回退直连下单”。

验证：
- 场景：
  - 同方向加仓、反向意图、持仓归零、冷却拦截。
- 指标：
  - `triggered_orders` 与订单服务一致。
  - `intercepted_orders` 与冷却/无仓位日志一致。

## 阶段3：方案A完整化（净目标持仓聚合）
目标：同资产多策略冲突统一归并到净目标仓位。

实施点：
- 意图聚合器（按 symbol/account）。
- 统一优先级（HardRisk/SL/Reverse/TP）。
- 强化归因与审计（每次决策保留 intent 快照）。

验证：
- 回测与仿真对照：
  - 固定 SL/TP vs 分批+聚合。
- 关键口径：
  - churn 次数下降。
  - 回吐率下降。
  - 平仓订单与策略预期一致。

## 验证执行建议
- 后端：`pytest tests/test_strategy_guardrails.py`
- 前端：`./scripts/run/frontend.sh check`
- 联调：
  - 启动后端：`./scripts/run/backend.sh restart`
  - 访问页面：`/exit-engine`
  - 用 `POST /risk/exit/settings` 写入 MES 的 SL/TP 并观察状态变更。
