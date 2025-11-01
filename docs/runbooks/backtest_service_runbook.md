# Backtest Service Operations Runbook

## 服务概览

- **组件名称**：Backtest Service (`backtest-service`)
- **容器镜像**：通过 `docker/backtest_service.dockerfile` 构建
- **监听端口**：`8108`
- **核心依赖**：Redis（状态通知、队列重放）、共享日志卷 `/app/logs`、回测产物目录 `/app/data`
- **关键脚本**：
  - `scripts/deploy_backtest.sh`：构建并部署镜像
  - `scripts/recover_failed_run.py`：恢复失败的回测任务（详见[恢复流程](backtest_service_recovery.md)）

## 部署流程

1. **构建镜像**

   ```bash
   ./scripts/deploy_backtest.sh --tag algo-trader/backtest:$(date +%Y%m%d%H%M)
   ```

   可选参数：
   - `--registry ghcr.io/winglight` 将镜像推送到指定注册表。
   - `--platform linux/amd64` 交叉编译。
   - `--push` 构建完成后自动 `docker push`。
   - `--compose-up` 构建结束后执行 `docker compose up -d backtest-service`。

2. **启停容器**

   ```bash
   docker compose up -d backtest-service
   docker compose logs -f backtest-service
   docker compose stop backtest-service
   ```

3. **配置日志接入 ELK**

   在 `.env` 或 compose 环境变量中启用：

   ```bash
   ELK_ENABLED=true
   ELK_HOST=logstash.internal
   ELK_PORT=5044
   ELK_PROTOCOL=tcp
   ELK_STATIC_FIELDS='{"service":"backtest","component":"backtest-service"}'
   ```

   启用后，`app_logging` 会通过 `SocketHandler/DatagramHandler` 直连 Logstash，并在日志中附带静态字段便于 Kibana 过滤。

4. **初始化回测数据库**

   回测服务依赖 MariaDB 中的 `runs`、`run_configs`、`fills`、`strategy_runs` 四张表。首次部署或需要重建结构时，使用 `mysql` 客户端导入初始化脚本：

   ```bash
   mysql -h <db_host> -u root -p < config/mariadb-backtest-init.sql
   ```

   导入完成后，可通过 `SHOW TABLES;` 和 `SHOW INDEX FROM <table>;` 核对表与索引是否创建成功：

   ```bash
   mysql -h <db_host> -u backtest -pbacktest backtest <<'SQL'
   SHOW TABLES;
   SHOW CREATE TABLE runs\G
   SHOW CREATE TABLE run_configs\G
   SHOW CREATE TABLE fills\G
   SHOW CREATE TABLE strategy_runs\G
   SQL
   ```

   日常排障时，也可借助 `SELECT COUNT(*) FROM <table>;` 快速确认数据是否持续写入。

## 运行健康检查

### FastAPI 健康探针

- `GET /healthz`
  - `status`: `ok`/`degraded`
  - `dependencies`: `redis`、`database`、`queues`
  - `metrics`: 最近一次的 Prometheus 指标快照（队列深度、run 延迟、撮合耗时等）

### Prometheus 指标 (`GET /metrics`)

关键指标：

| 指标 | 说明 |
| ---- | ---- |
| `backtest_run_latency_seconds{status=...}` | 回测执行耗时分布（`completed`、`failed`） |
| `backtest_run_dispatch_delay_seconds` | 从提交到启动的排队延迟 |
| `task_queue_depth{queue_name=...}` / `task_queue_inflight{...}` | API 网关队列深度与在途数量 |
| `backtest_active_runs` | 当前运行中的回测数量 |
| `matching_engine_execution_seconds{symbol=...}` | 撮合耗时直方图 |

## 冒烟测试

1. `docker compose up -d` 启动全部服务（包括 `redis`）。
2. 访问 `http://localhost:8000/healthz`，确认 `status=ok`。
3. 访问 `http://localhost:8000/metrics`，确认上述指标存在并非空。
4. 通过 `docker compose logs backend backtest-service` 检查日志，确保已输出 JSON 并带有 `service`、`component` 静态字段。
5. （可选）使用 `pytest tests/backtest/test_routes.py -k start_backtest` 验证 API 流程。

> **记录**：请在实施冒烟后，将健康检查响应、关键日志片段与版本信息追加到交接文档或工单中，便于审计。

## Redis 故障演练

1. 启动完整栈：`docker compose up -d`。
2. 通过 `docker compose stop redis` 模拟 Redis 故障。
3. 观察 `GET /healthz`：`dependencies.redis=false`，`status=degraded`，`metrics.queues` 中的深度保持最后一次快照。
4. 验证告警：
   - Prometheus 抓取 `/metrics` 应触发 `task_queue_depth` 静态值停止更新的告警（若已配置）。
   - ELK/Kibana 中应出现 `redis` 连接失败日志（级别 `ERROR`，携带 `service=backtest` 标签）。
5. 恢复 Redis：`docker compose start redis`。
6. 确认 `GET /healthz` 恢复 `status=ok`，并在 `/metrics` 中看到 `task_queue_depth` 恢复更新。
7. 若有回测卡在 `FAILED` 状态，可执行 `./scripts/recover_failed_run.py <run_id> --republish` 进行恢复。

> **记录**：演练结束后，将健康检查状态变化、Prometheus/ELK 告警截图或链接保存于运维周报。

## 附录

- [回测恢复流程](backtest_service_recovery.md)
- 日志路径：`/app/logs/backtest-service/backtest-service.log`
- 运行指标可在 Prometheus 中通过 `job="backend"` 或 `service="backtest"` 等标签筛选。
