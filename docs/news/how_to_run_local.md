# News Service 本地运行（Sources 模式）

## 1. 生成环境

```bash
python scripts/env/generate_news_service_env.py --overwrite
```

检查 `config/news_service.env`：

- `NEWS_SOURCE_CRAWLER_ENABLED=true`
- `NEWS_SOURCE_CRAWLER_HEADLESS=true`
- `NEWS_SOURCE_REQUEST_TIMEOUT=8`
- `NEWS_SOURCE_MAX_CONCURRENCY=4`

## 2. 启动服务

```bash
./scripts/run/backend.sh restart news
```

Docker 方式：

```bash
docker compose -f docker/docker-compose.yml up -d news-service
```

## 3. 健康检查

```bash
curl -sS http://127.0.0.1:8107/healthz
```

## 4. Source 管理与诊断

```bash
curl -sS http://127.0.0.1:8107/news/sources

curl -sS -X POST http://127.0.0.1:8107/news/sources/test \
  -H 'Content-Type: application/json' \
  -d '{"source_id":"ib-default","limit":5,"ingest":false}'
```

## 5. 前端

- `frontend-model-ops` 的 NewsDashboard 已接入 Sources 和 IB Diagnostics 面板。

页面操作指引：

1. 打开 `NewsDashboard` 页面后，先查看 `Source 列表`，确认目标源状态为可用。
2. 使用 `Test Source` 按钮触发单源拉取诊断，观察响应条数与耗时。
3. 在 `IB Diagnostics` 区域确认连接状态、错误计数与最近请求信息。
4. 若无数据返回，先检查 source 配置、网络可达性，再对照 `logs/news_fetch_requests.log`。

## 6. 日志

- 抓取请求日志：`logs/news_fetch_requests.log`
- LLM 请求日志：`logs/news_llm_requests.log`
