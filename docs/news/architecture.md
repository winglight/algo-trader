# News Service 架构说明（Source 重构后）

## 目标

- 新闻源从静态配置升级为可管理、可测试、可诊断。
- 支持 `ib` 与 `web_crawler` 两类 source，统一 ingest 管线。
- 外部抓取日志纳入审计链路。

## 模块结构

1. API 层：`src/news_service/api.py`
- `GET /news/sources`
- `PUT /news/sources`
- `POST /news/sources/test`
- 以及 `news / train / model / overview` 现有接口

2. Source 执行层：`src/news_service/sources/*`
- `base.py`: source 抽象
- `ib_source.py`: IB provider/conId/参数诊断
- `crawler_source.py`: list/detail 两级抓取
- `registry.py`: source 注册与运行时状态
- `fetch_logs.py`: 外部访问日志记录

3. Ingest 层：`src/news_service/background/ingestor.py`
- 统一标准化记录并写入仓储
- 维护 source runtime 状态快照

## 可观测与审计

- 外部抓取日志：`logs/news_fetch_requests.log`（JSONL）
- 字段包含：`source_id/provider/url/symbols/latency/items/error_class`
- source 健康事件会通过 audit reporter 对接 watchdog collector。

## 数据库变更说明

- 本次 News Source 重构不新增 MariaDB 结构化表。
- source 运行日志落文件（`logs/news_fetch_requests.log`），并通过审计事件进入 `audit_events` 做统计分析。

## 配置关键项

- `NEWS_SOURCE_CRAWLER_ENABLED`
- `NEWS_SOURCE_CRAWLER_HEADLESS`
- `NEWS_SOURCE_REQUEST_TIMEOUT`
- `NEWS_SOURCE_MAX_CONCURRENCY`
