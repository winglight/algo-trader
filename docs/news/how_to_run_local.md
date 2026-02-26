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

## 6. 日志

- 抓取请求日志：`logs/news_fetch_requests.log`
- LLM 请求日志：`logs/news_llm_requests.log`
