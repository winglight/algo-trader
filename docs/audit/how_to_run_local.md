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

## 3. 健康检查

```bash
curl -sS http://127.0.0.1:8109/healthz
curl -sS http://127.0.0.1:8110/watchdog/collect/healthz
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
