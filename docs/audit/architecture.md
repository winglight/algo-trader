# Audit Service 架构说明

## 目标

- 由 `watchdog collector` 统一采集各服务埋点事件，转发给 `audit-service`。
- `audit-service` 专注统计分析：漏斗、问题识别、AI 审计报告。
- 主前端集成 Audit 页面用于跨服务诊断。

## 模块划分

1. 采集层：`tools/service_watchdog.py`
- `POST /watchdog/collect/events`
- `GET /watchdog/collect/healthz`
- `GET /watchdog/collect/stats`

2. 分析层：`src/audit_service/*`
- `POST /audit/events/ingest`
- `GET /audit/funnel`
- `GET /audit/issues`
- `POST /audit/issues/{id}/resolve`
- `POST /audit/ai/analyze`
- `GET /audit/ai/reports`
- `GET /audit/collector/stats`（聚合展示 watchdog collector 调用/转发统计）

3. 事件上报 SDK：`packages/ati-shared-sdk/src/ati_shared_sdk/common/audit.py` / `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit_middleware.py`
- 各服务在关键链路上报标准化事件，watchdog 负责聚合与转发。

## 事件模型

- `event_id`, `event_name`, `event_time`
- `service`, `stage`, `level`
- `correlation_id`, `strategy_id`, `symbols[]`
- `client_id`, `session_id`, `params`

## 数据模型（MariaDB）

本地审计服务初始化 schema 为 `data/algo_trader.sql`（云平台审计功能则使用 `cloud/data/cloud_platform.sql`）：

- `audit_events`
- `audit_rollups_daily`
- `audit_issues`
- `audit_ai_reports`
- `audit_config_changes`

## 部署形态

- `audit-service` 独立容器（默认端口 `8109`）。
- 与主系统共享 Redis/MariaDB 实例，不新增独立中间件实例。
