# Exit & Simulation Workspace 12项任务清单

更新时间：2026-03-05

## 状态说明
- `[x]` 已完成
- `[ ]` 未完成

## 清单
1. `[x]` 统一入口页面：在 `/exit-engine` 内集成 Workspace 多标签页，并保留 legacy 标签。
2. `[x]` 前 5 个标签页左右布局改为 `1/4 : 3/4`。
3. `[x]` 节点级流程图支持点击交互，联动展示节点输入/输出/状态。
4. `[x]` Order Flow 配置支持保存、校验、dry-run 试跑，并持久化快照。
5. `[x]` Simulation Templates 支持默认模板安装、CRUD、克隆。
6. `[x]` 概率仿真支持 symbol 下拉（持仓/最近交易）与实时市场价回填。
7. `[x]` Sim Runs 支持后端筛选（`sim_run_id/decision_trace_id/status/symbol/strategy/time`）。
8. `[x]` Order Flow dry-run 支持场景预设（`sim_timeout/p_loss_breach/cooldown_hit/orders_reject`）。
9. `[x]` Dry-Run / Counterfactual / Audit 标签接入后端聚合接口并展示指标。
10. `[x]` Dry-Run 绩效指标补齐 `would_accelerate_exit` 等扩展项并在 UI 解释。
11. `[x]` Counterfactual 作业型接口（`/audit/counterfactual/jobs*`）与页面联动。
12. `[x]` Phase 2：Orders 显式列持久化 `decision_trace_id/sim_run_id/exec_plan_id`（不仅 raw_payload）。
