# Account 期权证据边界

`/internal/options/v1/accounts/{account_id}` 是独立内部接口。旧 `/account` 和 `/positions` 响应保持兼容；OPT/FOP/BAG 不进入旧 symbol 报价或旧 EE。

已实现 `GET capabilities`、`POST snapshots`、`GET positions`、`GET lifecycle-events`、`GET reconciliations/{checkpoint}`。读取严格绑定 broker/environment/account/profile/generation；查询中的 `execution_target` 是 JCS `[broker,environment,account_id]` 的 SHA-256。持仓分页游标绑定 checkpoint 与过滤条件，数据变化后必须重新查询。

新接口始终验证服务身份，不继承旧服务的匿名访问设置。部署通过 `ATI_OPTIONS_SERVICE_TOKENS` 注入 JSON 映射，键为服务名，值为每个服务独有、至少 32 个可见 ASCII 字符的随机凭据。不得提交真实凭据。此 Account API 只接受 `options`、`risk`、`orders` 的 Bearer token；角色由凭据决定，调用者不能用 header 自报身份。未配置时返回 `SERVICE_AUTH_UNCONFIGURED`，没有默认口令。

`AccountServiceResources` 提供 `option_broker_evidence` 与 `option_orders_ownership` 两个独立端口，均通过服务 HTTP 客户端实施，不导入另一个服务的 repository。前者检查当前执行目标、读取明确的权限和 broker 净持仓；后者读取 Orders 已归属 lots/checkpoint。收集前后都校验当前目标。`POST snapshots` 仅接受 context、refresh 和完整性/时效要求，不能上传余额、持仓或归属事实。

数据库启动时装配 `OptionAccountRepository`。当前 adapter/runner 和 Orders 的生产采集端口仍在开发；端口缺失时返回明确的 503，不退回旧浮点账户 API，也不合成空仓。尚未实现异步 `POST reconciliations` 任务入口，其任务 journal 随后续 Orders/runner 接线交付。

证据表及 SQL 升级入口在 `data/algo_trader.sql`；公共安装仓库同步相同 schema。快照、活动修订、checkpoint 和 outbox 在同一事务中提交。活动金融身份排除 profile/generation，乱序更正会阻断完整性直至前序到齐，外部 lot 和交割不会自动分配给组合。

开发验证使用显式 `ATI_OPTIONS_TEST_DB_URL`，数据库名必须以 `ati_options_test` 开头。API fixture 与 MariaDB 验证不属于券商 Paper/Live 认证。
