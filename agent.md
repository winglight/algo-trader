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
