# SOXS 日线 latest-bar 504 与 VPS 内存恢复（2026-10-15）

## 根因与证据

用户打开 K 线图时，`GET /market/bar/latest?symbol=SOXS&timeframe=bar_1d` 等待到 Cloudflare 返回源站超时。

Gateway 的 `force_refresh` 默认 false，但 HTTP 客户端仅在 true 时转发该参数。Market Data 路由默认却为 true。因此普通读请求意外变成券商历史快照刷新，等待合约/历史请求锁和历史数据 RPC，且路由没有总时限。共享 SDK 的客户端也有同一参数遗漏。

在线对比：显式 `force_refresh=false` 约 5ms 返回已有 SOXS 日线；省略参数的请求超过 6 秒仍未返回。同时历史回填日志有 IB 超时。修复读取链路不能保证券商永远及时返回，因此同时设置请求时限。

排查期间 13:21:50 UTC 内核日志确认 global OOM 杀死 Redis。随后 watchdog 无法读取授权状态，按原有规则停止业务服务。13:22:54 UTC 授权恢复 active，但服务尚未启动。此事件另行造成容器 DNS 查找失败；不是 Cloudflare 超时设置造成的。

## 代码修复

- Gateway 与 SDK 明确转发 `force_refresh=false/true`，兼容独立部署、默认值不同的旧行情服务。
- Market Data 路由默认不强刷；仍允许显式强刷。
- Market Data 单次读取（含 subscription 缺失后的 symbol fallback）总预算 8 秒，超时取消请求并返回 503。
- Gateway 与 SDK 的 latest-bar 调用总预算 12 秒，覆盖客户端内部准备/重试，避免多次网络重试累计拖至边缘代理超时。
- 保留未找到数据的 404、订阅歧义的 409、既有可用性错误映射及合约/timeframe 参数。

未修改策略、账户、订单或 Cloudflare 超时设置。

## 验证

- 根仓库相关测试：174 通过，包括两种客户端对接真实 ASGI 路由、旧服务默认值兼容、强刷、取消超时、fallback、K 线聚合、合约解析与流恢复。
- SDK 独立测试：5 通过，包含显式 false/true、请求取消及历史缓存回归。
- Cloud 直接消费者：6 通过、2 失败。两项失败为 `test_market_bars_realtime_skips_stale_history_cache` 和 `test_market_bars_node_refills_short_history_cache_from_historical_source`；使用修改前 SDK API 模块复测，同样失败。没有修改 Cloud 当前其他任务的工作文件。
- 两个镜像离线导入、常量预算检查及补丁编译通过。
- 部署后通过现有券商快照 API 恢复 SOXS 真实日线，返回 200，约 0.613 秒。
- 随后不传 force_refresh 的行情 HTTP 请求连续三次 200，约 0.031 / 0.076 / 0.011 秒。
- 实际 Gateway 客户端通过独立行情服务读取 SOXS 日线约 0.030 秒，symbol 和 timestamp 正确。
- 外网已登录页面未完成自动化验收：尝试既有环境管理员凭据登录返回 403；没有继续猜测凭据、绕过鉴权或声称完成浏览器图表验证。

## 内存恢复与非关键容器

有效授权恢复后，启动此前被停止的原业务容器。按用户要求关闭非关键 Docker，并保留交易链路、IB、Redis、MariaDB、Cloud 授权依赖及一个研究 worker。

停止以下 9 个容器，不删除数据或镜像：

- `buildx_buildkit_algo-trader-public-builder0`
- `buildx_buildkit_algo-trader-builder0`
- `cloud-setup-atlas`
- `cloud-edge-under-test`
- `cloud-setup-site`
- `cloud-ib-gateway-web-vnc`（辅助入口，IB 本体保留）
- `cloud-strategy-studio-worker-2`
- `cloud-strategy-studio-worker-3`
- `cloud-strategy-studio-worker-4`

停止额外 worker 前，其 `/strategy-studio/workers` 接口报告活动和排队数量均为零。初次清理后采样可用内存约 2.3GB。发现 Cloud watchdog 会将 worker 自动补足为 4 个后，进一步将 `cloud/config/cloud_service_watchdog.env` 的 `SERVICE_WATCHDOG_STUDIO_WORKER_POOL_CONTAINER_COUNT` 及 `cloud/config/strategy_studio_service.env` 的 `STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT` 均设为 1；通过既有配置 API 热更新主服务，并仅重建 Cloud watchdog。两个原环境文件以权限 600 备份于本次热修复目录，不导出凭据。启用 `/swapfile-ati-emergency` 2GB 临时交换文件，使总交换空间为 4GB；没有写入 fstab，重启后该临时增量不会自动启用。关闭这些容器降低当前资源压力，不代表已完成长期容量规划或 Cloudflare 站点迁移。

辅助站点尚未迁移 Cloudflare。需要迁移时先核对动态后端、安装流程及域名路由；当前按用户点名停服。

## 发布与回滚

在此前 runtime-reliability / qqq-bar-recovery 镜像上只叠加本次方法补丁：

- `ati-backend:soxs-latest-bar-20261015`
- `ati-market-data:soxs-latest-bar-20261015`

备份目录 `/home/ubuntu/ati-local-runtime/hotfixes/soxs-latest-bar-20261015/` 保存原 Compose override、原镜像 ID/引用、最小方法补丁及构建日志。先发布 Market Data 并确认健康，再发布 Backend；保留 Strategy SPEC 的 QQQ 修复版本。

回滚时恢复该目录的 `backup-docker-compose.override.yml`，仅重建 `market-data-service backend`。普通辅助容器可按原名称 `docker start` 恢复。恢复研究 worker 容量前，应先还原上述两个环境数量键并同步运行时配置，避免 watchdog 再次缩容。临时交换文件只能在系统有足够可用内存时 swapoff，避免回滚本身触发 OOM。

SDK 独立 main 提交 `87307af`。根项目通过既有 symlink 使用 SDK；SDK 不是 Git 子模块。adapters / frontend 本次没有变更，保留已提交引用，无需制造新的子模块提交。
