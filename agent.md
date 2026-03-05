# Simulation Service Onboarding

## 运行方式
- 本地运行环境采用 Docker 容器挂载项目目录到 `/app` 的方式。
- 新增服务必须保持与现有服务一致的约定：容器内运行、代码来自宿主机挂载、日志写入 `/app/logs`。

## Simulation Service
- 服务入口：`src.sim_service.application:create_app`
- 默认端口：`8111`
- 后端脚本启动：`./scripts/run/backend.sh sim`
- Docker Compose 服务名：`simulation-service`
- Docker 容器名：`algo-trader-sim`

## 环境文件
- 模板文件：`config/sim_service.env.example`
- 生成脚本：`scripts/env/generate_sim_env.py`
- 默认输出：`config/sim_service.env`
- 若容器启动时发现缺少服务专属 env，必须先执行生成脚本。
- 生成时必须将 Redis / 服务地址替换为容器网络中的可达主机名，不能直接保留宿主机 `127.0.0.1`。

## 服务发现与主程序接入
- Simulation Service 必须注册到 Redis 服务发现，注册键沿用 `services:registry`。
- 默认服务名：`simulation`
- Risk 服务可通过服务发现或显式 `RISK_SIM_BASE_URL` 调用 Simulation Service。
- 主程序侧的跨模块规格变更，必须同步更新 `docs/specification.md`。

## 日志与审计
- Simulation Service 日志目录：`logs/sim_service`
- 日志需包含至少以下链路字段（如可用）：`correlation_id`、`decision_trace_id`、`sim_run_id`
- dry-run 模式下，Risk 服务必须产出审计事件，但不得改变真实订单流。

## Phase 0 / 1 验证
- Phase 0：
  - `./scripts/run/backend.sh sim`
  - `GET http://127.0.0.1:8111/healthz`
  - `GET http://127.0.0.1:8111/readyz`
- Phase 1：
  - 打开 `SIM_SERVICE_DRY_RUN=true`
  - 通过 Risk Exit Intent 入口触发一次退出意图
  - 验证返回的 exit intent 记录中包含 `decision_trace_id`，并在有仿真服务可达时包含 `simulation` 摘要
  - 验证真实订单流未被改变，仅新增审计/日志事件

## 前端使用说明（当前工作台）
- 前端入口：`http://127.0.0.1:5173/exit-engine`
- `Order Flow Studio`：
  - 可编辑并保存订单流节点参数
  - 支持按“选中节点”编辑该节点全量 JSON 参数并回写配置
  - 可编辑 `symbol / strategy` 覆盖规则（JSON）
  - 可点击流程节点查看节点级输入/输出/状态
  - 可执行“校验当前配置”与“场景试跑”
  - 场景试跑支持预设：`sim_timeout / p_loss_breach / cooldown_hit / orders_reject`
  - 配置保存后可在 `Feature Flags` 查看最近配置快照
- `概率仿真`：
  - 支持从持仓/最近交易中选择 `symbol`
  - 优先读取市场服务最新价格，拿不到时回退到账户持仓的 `markPrice`
  - 展示行情来源与更新时间，支持手动刷新行情快照
  - 可将 Simulation 模板应用到当前仿真参数
- `Templates`：
  - 支持安装默认 Simulation 模板
  - 支持 Simulation 模板的创建、修改、删除、克隆
- `Sim Runs`：
  - 用于查看最近仿真运行记录、状态、`sim_run_id / exec_plan_id / EV / P(loss)`
  - 支持按 `sim_run_id / decision_trace_id / status / symbol / strategy / time range` 后端筛选，并查看当前选中运行详情
- `Counterfactual / Dry-Run / Audit`：
  - 优先读取主程序聚合接口 `/sim/analytics/*`
  - 支持 Counterfactual 作业接口：`/audit/counterfactual/jobs*`
  - 不再只依赖前端临时聚合
- `Feature Flags`：
  - 支持编辑灰度范围（symbol / strategy / template allowlist 与 rollout percent）

## 当前建议验证步骤
- 后端：
  - `GET http://127.0.0.1:8000/config/order-flow`
  - `GET http://127.0.0.1:8000/config/order-flow/snapshots`
  - `POST http://127.0.0.1:8000/config/order-flow/validate`
  - `POST http://127.0.0.1:8000/config/order-flow/dry-run`
  - `GET http://127.0.0.1:8000/sim/templates`
  - `GET http://127.0.0.1:8000/sim/runs`
  - `GET http://127.0.0.1:8000/sim/runs/detailed`
  - `GET http://127.0.0.1:8000/sim/runs?status=completed&symbol=MNQ&strategy_id=workspace&created_from=2026-03-05%2000:00:00`
  - `GET http://127.0.0.1:8000/sim/analytics/counterfactual`
  - `GET http://127.0.0.1:8000/sim/analytics/dry-run`
  - `GET http://127.0.0.1:8000/sim/analytics/audit`
  - `POST http://127.0.0.1:8000/audit/counterfactual/jobs`
  - `GET http://127.0.0.1:8000/audit/counterfactual/jobs/{job_id}`
  - `GET http://127.0.0.1:8000/audit/counterfactual/jobs/{job_id}/result`
  - `GET http://127.0.0.1:8101/orders?decision_trace_id=...&sim_run_id=...&exec_plan_id=...`
- 前端：
  - 打开 `/exit-engine`
  - 在 `Templates` 中安装默认模板并编辑保存一套模板
  - 在 `Order Flow Studio` 中点击节点、执行校验、执行场景试跑
  - 在 `概率仿真` 中确认 `Market Price` 有值，并触发一次仿真
  - 在 `Sim Runs` 中确认出现最近仿真记录
