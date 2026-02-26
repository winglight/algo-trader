# Backtest Architecture

## 目标

- 新增 `backtest-service`，对 `strategy-service` 暴露 account/orders/market-data 的同形 API。
- `strategy-backtest` 复用现有策略服务代码，仅通过环境变量切换下游依赖到 `backtest-service`。
- 与主系统共享同一 Redis/MariaDB 实例，但使用独立 Redis DB 和独立 MariaDB 数据库隔离数据。

## 容器组

- `backtest-service`（默认端口 `8108`）
- `strategy-backtest`（默认端口 `8204`）

容器编排文件：`docker/docker-compose.backtest.yml`

## 接口同形范围

`backtest-service` 当前提供：

- `GET /healthz`
- `POST /market/subscription/start`
- `GET /market/subscription`
- `POST /market/subscription/resubscribe`
- `POST /market/subscription/stop`
- `GET /market/bar/latest`
- `GET /market/dom/latest`
- `GET /market/ticker/latest`
- `POST /orders`
- `GET /orders`
- `POST /orders/sync`
- `GET /positions`
- `GET /account/positions`
- `GET /account/summary`
- `POST /account/subscribe`
- `POST /account/unsubscribe`
- `POST /backtest/runs`
- `GET /backtest/runs`
- `GET /backtest/runs/{run_id}`
- `GET /backtest/runs/{run_id}/events`
- `GET /backtest/runs/{run_id}/report`
- `POST /backtest/compare`

## 数据隔离策略

- Redis：`REDIS_URL=.../8`（或 `BACKTEST_REDIS_URL=.../8`）。
- MariaDB：`MARIADB_URL=.../algo_trader_backtest`（或 `BACKTEST_MARIADB_URL`）。
- 初始化脚本：`public/mariadb_backtest_init.sql`
  - 通过 `LIKE` 复用 live 库中的 `strategies`、`strategy_risk_settings` 表结构。
  - 新增 `backtest_runs/backtest_run_events/backtest_orders/backtest_fills/backtest_reports`。

## 可复现性约束

- 回放引擎 `ReplayEngine` 使用稳定哈希种子（非 Python `hash`）生成价格扰动。
- 相同输入（symbol + 调用序列）跨进程可重现同一价格序列，便于回归验证。

## 独立前端

- 新增独立前端目录：`frontend-backtest/`
- 运行方式：
  - 本地静态服务：`./scripts/run/frontend_backtest.sh dev`
  - 容器模式：`docker compose -f docker/docker-compose.backtest.yml up -d frontend-backtest`
