# Phase 1 部署与运行手册

> 状态：`IMPLEMENTED_AWAITING_ACCEPTANCE`  
> 适用版本：Broker SDK `1.0.0` / protocol `1.0`  
> 部署类型：非滚动、破坏性维护；删除全部订单与成交历史

## 1. 适用范围与禁止事项

本手册只部署 Orders 通用字段硬切换、Broker SDK 和 watchdog 维护租约，不接入 Alpaca、不迁移 adapter 仓库、不启用 adapter 切换 UI。

禁止：

- 在旧、新 Orders 进程并存时执行；
- 直接使用 Docker CLI/API 停止或恢复业务容器；
- 在没有 watchdog 维护租约时执行 reset；
- 存在运行策略、挂单或持仓时继续；
- reset 失败后自动启动服务或切换到 Sim；
- 使用本文命令处理生产库前跳过备份与人工复核。

## 2. 部署前准备

1. 停止传统策略与所有 Strategy Spec deployment，并从 UI/API 确认状态。
2. 保存 schema-only dump；如需要整体恢复能力，再保存完整数据库备份。备份不用于字段迁移。
3. 在 `config/service_watchdog.env` 配置唯一随机值：

   ```text
   SERVICE_WATCHDOG_MAINTENANCE_TOKEN=<至少 32 bytes 随机值>
   ```

4. 同一 release 部署 SDK、watchdog、后端和前端代码。此时不要启动依赖新 schema 的 Orders 进程。
5. 设置命令行环境：`SERVICE_WATCHDOG_URL`、`SERVICE_WATCHDOG_MAINTENANCE_TOKEN`、`MARIADB_URL`。禁止把 token 或 DSN 写进命令历史、文档或审计日志。
6. 记录本次唯一 `reset_run_id`，例如 `phase1-20260715T030000Z`。

## 3. 先执行 dry-run

Dry-run 不连接 watchdog、不执行 DML/DDL，只输出目标数据库、reset ID 和步骤清单：

```bash
conda run -n py311 python scripts/maintenance/reset_order_adapter_schema.py \
  --dsn "$MARIADB_URL" \
  --expected-database <database-name> \
  --reset-run-id <reset-run-id>
```

确认输出中数据库名、步骤和 reset ID 正确。DSN 必须显式选择数据库；系统库和空数据库名会被拒绝。

## 4. 获取维护租约

调用 `POST /watchdog/actions/maintenance/acquire`。请求头使用 `X-Watchdog-Maintenance-Token`，body 必须严格为：

```json
{
  "reason": "Phase 1 Orders schema reset",
  "reset_run_id": "<reset-run-id>",
  "services": [
    "strategy",
    "strategy-spec",
    "risk",
    "account",
    "orders",
    "broker-runner"
  ],
  "ttl_seconds": 3600
}
```

Watchdog 在停止服务前 fail-closed 检查：broker 挂单、broker/account 持仓、Orders active orders、已启用传统策略和 running Spec deployment。任一接口不可达、响应不可解析或计数非零都会拒绝租约。成功后按上述上游到下游顺序停止服务，并持久化租约。

使用带相同认证头的 `GET /watchdog/actions/maintenance/status` 确认：

- `status=active`；
- `reset_run_id` 完全一致；
- `preflight.verified_at` 存在且所有 blocker 为 0；
- `stopped_services` 包含全部六个服务。

TTL 到期只会变为 `expired_requires_operator`，不会自动启动服务。

## 5. 执行破坏性 reset

人工再次确认订单历史永久删除，然后执行：

```bash
conda run -n py311 python scripts/maintenance/reset_order_adapter_schema.py \
  --dsn "$MARIADB_URL" \
  --expected-database <database-name> \
  --reset-run-id <reset-run-id> \
  --watchdog-url "$SERVICE_WATCHDOG_URL" \
  --confirm-delete-order-history
```

工具行为：

- 验证 maintenance lease 和 preflight evidence；
- 获取 MariaDB named lock；
- 再次检查 running Spec deployment 与本地 active order；
- 将 `news_trade_execution`、`position_groups`、`spec_runtime_events` 的订单引用置空；
- 删除 fills/orders；
- 按可检测 checkpoint 删除旧字段/索引并增加 adapter-scoped 字段/索引；
- 校验新 schema、索引与空表；
- 写入 `logs/phase1_order_schema_reset.jsonl`，输出 `schema_verification_token`。

MariaDB DDL 会隐式提交。任何失败都必须保持服务停止，根据审计日志最后一个 checkpoint 修复到完整新 schema，或整体恢复部署前备份。

## 6. 释放维护租约与恢复顺序

把 reset 工具输出的 token 提交到 `POST /watchdog/actions/maintenance/release`：

```json
{
  "reset_run_id": "<reset-run-id>",
  "schema_verification_token": "<reset 输出值>"
}
```

Watchdog 只按以下顺序恢复：

```text
broker-runner -> orders -> account -> risk -> strategy-spec -> strategy
```

任一步失败会进入 `release_failed_requires_operator` 并停止，不执行第二控制路径。

## 7. 启动后验证

1. 检查 Broker Runner `:8115`、Orders `:8101`、Account `:8100`、Risk `:8103`、Strategy Spec `:8114`、Strategy `:8104` 的 health/ready。
2. 确认 Orders readiness 没有 schema mismatch。
3. 使用 Sim 完成最小 contract 验证；Sim 订单不得写入 live Orders 表。
4. 使用 IBKR Paper 完成下单、查询、取消和一笔成交，确认 API/事件只出现 `adapter_id/adapter_order_id/adapter_order_ref/adapter_execution_id`。
5. 验证相同 native ID 在不同 adapter namespace 不冲突；UUID fake adapter ID 没有整数转换。
6. 验证前端订单详情显示 adapter 和通用标识，开/平仓只使用 `positionEffect`。
7. 人工确认前不要恢复自动策略运行。

## 8. 回滚

代码回滚不能保留 Phase 1 后产生的订单数据：

1. 重新获取/保持 watchdog 维护租约；
2. 回退 Phase 0 release；
3. 使用 Phase 0 初始化 SQL 重建 Orders/fills，并清空 Phase 1 订单域数据；
4. 如必须恢复旧历史，只能整体恢复部署前备份；
5. 通过 watchdog 恢复服务并执行 Phase 0 contract tests。

不提供反向字段迁移、legacy view、旧 JSON alias 或 Sim fallback。
