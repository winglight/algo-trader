# Audit Service 本地运行

## 1. 生成环境

```bash
python scripts/env/generate_audit_service_env.py --overwrite
```

检查：

- `AUDIT_SERVICE_URL=http://127.0.0.1:8109`
- `AUDIT_COLLECTOR_URL=http://127.0.0.1:8110`

## 2. 启动服务

```bash
./scripts/run/backend.sh restart audit
```

如需全链路（含 watchdog 与其他服务埋点）：

```bash
./scripts/run/backend.sh restart
```

Docker 方式（含 collector）：

```bash
docker compose -f docker/docker-compose.yml up -d audit-service service-watchdog
```

说明：`audit-service` 容器启动时会检查 `config/audit_service.env`，缺失时自动生成。

## 3. 健康检查

```bash
curl -sS http://127.0.0.1:8109/healthz
curl -sS http://127.0.0.1:8110/watchdog/collect/healthz
curl -sS http://127.0.0.1:8109/audit/collector/stats
```

## 4. 最小验收

```bash
curl -sS -X POST http://127.0.0.1:8110/watchdog/collect/events \
  -H 'Content-Type: application/json' \
  -d '{"events":[{"event_id":"demo-1","event_name":"market.subscription.ok","event_time":"2026-02-26T09:00:00Z","service":"market_data","stage":"market_data","level":"info","params":{"symbol":"MNQ"}}]}'

curl -sS 'http://127.0.0.1:8109/audit/funnel'
curl -sS 'http://127.0.0.1:8109/audit/issues'
```

## 5. 日志

- watchdog collector 队列：`logs/service_watchdog.collector.queue.jsonl`
- audit service：`logs/audit_service/*`

## 6. 页面操作指引（主前端 Audit 页）

1. 打开 `http://127.0.0.1:5173`，进入 `Audit 分析` 页面。
2. 使用顶部日期范围控件（默认当天）选择 `开始日期/结束日期`，点击“刷新数据”。
3. 在 `Watchdog Collector` 卡片核对：
   - `采集接口调用数`
   - `接收事件 / 转发成功 / 转发失败 / 队列长度`
4. 如漏斗为 0 且调用数持续增长，优先检查 `audit-service` 与 `watchdog` 连通和 `AUDIT_SERVICE_URL` 配置。
