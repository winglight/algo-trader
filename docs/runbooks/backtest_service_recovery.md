# Backtest Service 恢复流程

本手册描述在回测任务失败、Redis 故障或指标异常时的恢复步骤。默认假设 `docker compose` 栈与 Prometheus/ELK 监控已部署。

## 1. 快速定位

1. **确认健康状态**
   ```bash
   curl -s http://backend:8000/healthz | jq
   ```
   - `status=degraded` 且 `dependencies.redis=false`：优先恢复 Redis。
   - `metrics.recent_runs.failed` 显示最新失败耗时：表明 run 逻辑异常。

2. **查看监控**
   - Prometheus：`backtest_run_latency_seconds`、`matching_engine_execution_seconds`。
   - Kibana：过滤 `service:"backtest" AND level:"ERROR"`。

## 2. 恢复 Redis

1. 启动 Redis：
   ```bash
   docker compose start redis
   ```
2. 验证 `/healthz` 中 `redis=true`。
3. 查看 `/metrics`，确认 `task_queue_depth`、`task_queue_inflight` 开始更新。

## 3. 回测任务恢复

使用 `scripts/recover_failed_run.py` 将 run 状态置为 `PENDING` 并广播最新状态。

```bash
./scripts/recover_failed_run.py <run_id> --status pending --republish
```

参数说明：
- `--status`：可选值 `pending`、`running`、`completed`、`failed`、`cancelled`。
- `--republish`：向 Redis 发布最新状态，供 WebSocket 订阅与监控面板刷新。

脚本执行逻辑：
1. 加载 `BacktestAppSettings` 与数据库配置。
2. 使用 `RunRepository` 更新 `runs` 表状态，并写入 `updated_at`。
3. 在 `--republish` 时，使用 `RedisRunStatePublisher` 将 `BacktestRun` 对象推送到 `backtest:runs:<run_id>` 频道。
4. 自动释放数据库/Redis 连接。

## 4. 复盘与回归测试

1. 使用 `pytest tests/backtest/test_flow.py -k completed` 验证核心流程。
2. 重新触发失败场景的回测，并在 `/metrics` 中确认：
   - `backtest_run_latency_seconds{status="completed"}` 增加观测。
   - `matching_engine_execution_seconds{symbol=...}` 正常出值。
3. 记录操作时间、处理人、run_id、最终状态于运维日志。

## 5. 常见异常

| 症状 | 处理措施 |
| ---- | -------- |
| `redis` 恢复后 `task_queue_depth` 长时间 >0 | 检查后台服务是否消费队列，必要时执行 `docker compose restart backend`。
| `/metrics` 返回 503 | 检查应用是否成功加载 `ObservabilityMetrics`（查看后台日志 `metrics subsystem is not initialised`）。
| `recover_failed_run.py` 无法连接数据库 | 确认 `.env` 中的数据库凭据，或显式设置 `DATABASE_URL` 环境变量后重试。

## 6. 变更记录

- **2024-11-XX**：新增 Prometheus 指标、ELK 日志推送；加入自动恢复脚本。

> **建议**：每次恢复后，将相关指标截图（健康探针、Prometheus 图表、ELK 日志）附加到事故工单，作为复盘依据。
