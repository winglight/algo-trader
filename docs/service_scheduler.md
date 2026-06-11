# Service Watchdog HTTP Scheduler

统一调度器运行在 `service-watchdog` 容器内，用于按 cron 调用业务服务 HTTP 接口。调度器只负责到点触发、记录状态和失败信息，不直接导入业务服务代码，不直接访问业务数据库。

## 设计边界

- 调度执行器位置：`tools/service_scheduler.py`。
- 运行入口：`tools/service_watchdog.py`。
- 配置入口：`SERVICE_WATCHDOG_SCHEDULED_JOBS`。
- 状态文件：`logs/service_watchdog.state.json` 中的 `scheduled_jobs` 字段。
- 调度任务必须通过 HTTP 调用业务服务接口实现业务动作。
- 业务服务必须在接口内完成权限、开关、幂等、业务校验与审计记录。

## 配置格式

`SERVICE_WATCHDOG_SCHEDULED_JOBS` 是 JSON 数组。每个 job 支持：

```json
{
  "name": "strategy_studio_research_collect",
  "enabled": true,
  "cron": "0 8 * * *",
  "timezone": "UTC",
  "method": "POST",
  "url": "http://strategy-studio-service:8112/strategy-studio/research/collect-runs/scheduled",
  "body": {},
  "headers": {},
  "timeoutSeconds": 120,
  "runWindowSeconds": 300
}
```

字段说明：

- `name`：唯一任务名，用于状态记录与重复执行保护。
- `enabled`：是否启用。
- `cron`：5 段 cron，格式为 `minute hour day month weekday`。
- `timezone`：cron 解释时区，例如 `UTC` 或 `America/New_York`。
- `method`：支持 `GET`、`POST`、`PUT`、`PATCH`。
- `url`：目标业务接口。
- `body`：非 GET 请求的 JSON body。
- `headers`：附加 HTTP header。
- `timeoutSeconds`：单次 HTTP 调用超时。
- `runWindowSeconds`：容忍 watchdog 循环漂移的执行窗口。同一 `name + scheduled_at` 只会执行一次。

## 当前内置调度任务

Docker Compose 默认配置两个 job：

```json
[
  {
    "name": "strategy_studio_research_collect",
    "enabled": true,
    "cron": "0 8 * * *",
    "timezone": "UTC",
    "method": "POST",
    "url": "http://strategy-studio-service:8112/strategy-studio/research/collect-runs/scheduled",
    "body": {},
    "timeoutSeconds": 120,
    "runWindowSeconds": 300
  },
  {
    "name": "strategy_spec_runtime_reports",
    "enabled": true,
    "cron": "0 1 * * *",
    "timezone": "America/New_York",
    "method": "POST",
    "url": "http://strategy-spec-service:8114/spec/runtime/reports/scheduled/run",
    "body": {},
    "timeoutSeconds": 120,
    "runWindowSeconds": 300
  }
]
```

## 业务接口要求

新增调度任务时，业务服务需要先提供一个专用 HTTP 接口：

- 接口必须可幂等重复调用。
- 接口必须读取业务自身开关，例如 `collectEnabled` 或 runtime evaluation `enabled`。
- 接口必须返回明确结果，例如 `ok`、`skipped`、`generatedCount`、`runId`。
- 接口必须把业务执行记录写入自身业务表或日志。
- 接口不得依赖前端轮询触发。

## 禁止事项

- 禁止在业务服务中新增常驻 cron loop、APScheduler、Celery beat 或容器内 crontab 来执行项目内业务定时任务。
- 禁止在 `service-watchdog` 中导入业务服务模块来直接调用业务函数。
- 禁止让前端通过轮询模拟定时任务。
- 已有业务服务内置调度应迁移为统一 HTTP scheduler job。
