# Audit Service 架构说明

## 目标

- 由 `watchdog collector` 统一采集各服务埋点事件，转发给 `audit-service`。
- `audit-service` 专注统计分析：漏斗、问题识别与诊断工具。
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


## 自动发现协议

正常部署不需要配置 collector 或 audit 地址。生产服务使用已有 Redis 服务注册表：

- Watchdog 在 HTTP listener 成功启动后，以 `audit-collector` 注册自身实际地址；metadata.audit_collector 的 version=1，并提供 events_path、stats_path、health_path
- Audit Service 以原有 `audit` 服务名注册，metadata.audit_ingest 提供 version=1 和 events_path
- 六个 Trading 事件生产者复用各自已有服务发现或 Redis manager；Audit 页面统计也从同一注册信息解析 endpoint
- 路径必须是注册服务同源的绝对路径，不接受外部 URL；心跳超过合同约定有效期的实例不再用于发送
- 发现缓存为 5 秒；Audit 专用调用在注册消失、离线、过期或元数据无效时清空旧地址，其他服务原有缓存策略不变
- 显式 AUDIT_COLLECTOR_URL / SERVICE_WATCHDOG_COLLECTOR_URL / AUDIT_SERVICE_URL 继续作为兼容覆盖；AUDIT_COLLECTOR_ENABLED=0 继续关闭上报

发现或传输失败不会阻塞交易调用。上报任务受已有并发上限与超时控制，失败计入 dropped_count，诊断日志限速；Watchdog 已接收的事件继续保留在原有磁盘队列，等待 Audit 注册/恢复后转发。进程重启前未完成的生产者后台任务不具有持久化保证。

发布须同时更新共享 SDK 与 Trading 服务/Watchdog 镜像或源码；旧 SDK 不认识发现绑定参数。只改配置或只更新一个组件不构成修复验收。

当前 AuditRepository 的事件与问题查询仍使用内存数据，服务重启会清空这些历史；本修复仅恢复发现与采集链路，不实施数据库迁移。

注册表键沿用现有配置：collector 在 SERVICE_DISCOVERY_REGISTRY_KEY 下注册（默认 services:registry），Audit 统计使用同一发现键；Watchdog 发现 audit 时可用显式 AUDIT_SERVICE_REGISTRY_KEY 指向独立的 Audit 注册表。各服务已有 discovery key 必须与目标服务的注册表一致，分离注册表的部署需保持原有这些键的一致性，不新增 audit endpoint 配置。
