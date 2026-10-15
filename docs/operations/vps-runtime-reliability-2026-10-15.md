# VPS 交易运行时故障修复（2026-10-15）

## 结论与根因

本次从 VPS 文件日志核对了用户报告的 07:28–07:47 ET（11:28–11:47 UTC）窗口，修复代码并在原有 0.1.44 镜像上构建最小修复层。六类日志不是同一个网络故障。

| 现象 | 证据及根因 | 修复 |
| --- | --- | --- |
| MNQ 价格流无数据关闭，stale 持续出现 | IB `stream_real_time_price` 在第一条 tick 到达时取消了 `unfinished` 集合中的长期错误 Future。下一轮读到已取消的 Future，触发 `CancelledError`，Broker 发布 CANCELLED。首条数据如早于 Redis 订阅建立还会表现为“无数据关闭”。快照与重连只能暂时补救。线上安装的 IB 插件确认包含相同实现。 | 仅取消本轮 queue waiter，错误 Future 保留至订阅结束；退出时统一清理。内置客户端和独立 IB 插件同时修复。 |
| Redis ping 失败后 7 条重连 | 11:47:44 UTC 明确为 `Error -3 connecting to redis:6379. Temporary failure in name resolution.`，随后多个 stream、账户、持仓等订阅报告 `Connection closed by server`。SDK 在获取新 pubsub 引用时 ping 共享客户端，任一次失败就关闭整个客户端/连接池，扩大为其他订阅断线。 | 已存在的共享 pool 不做破坏性获取检查；由各订阅的心跳和连接重试恢复。首次建立仍校验连接，引用计数和最终释放保留。DNS 抖动的宿主机触发原因未被独立证实，不声称修复了 Docker DNS 本身。 |
| QQQ/MNQ 历史缓存 2 秒超时 | 日志确认 QQQ 5m、MNQ 5m/1h/1d 超时。Redis slowlog 显示行情服务反复 `LRANGE market:history_cache:bars:MNQ:bar_1m 0 -1`；`HistoryCacheManager.status()` 为得到两个时间边界读取、解码并排序整个历史列表。 | 利用既有按时间排序的缓存，只读取首尾各一条；不调整 2 秒超时，也不放松历史覆盖校验。 |
| Risk/EE SPEC ERROR | 原始堆栈是 Risk 对 `/internal/runtime/risk-ee-spec` 的 `httpx.ReadTimeout`，不是 SPEC 校验异常。该读接口为所有 running deployment 重建并写入 runtime projection，额外增加数据库与计算负载。 | 直接从持久化 deployment、版本 bundle 和有效 SPEC 构建权威快照，不重建 runtime projection。失败仍保留 fail-closed 行为，不改日志级别掩盖故障。 |
| Cloud license monitor failed | 11:42:03 UTC 是 `401 Invalid session`。VPS 同时保存了过期浏览器 session 与有效至 11 月 14 日的 Runtime token；后台 revalidate/renew/heartbeat 优先选择了 session，导致续期失败，状态变成 grace_offline。 | 后台检查优先使用有效 Runtime token，token 不可用时保留 session 路径；同步云请求移到线程执行，避免阻塞 API event loop。 |
| Screener market snapshot unavailable | 三条候选的日志是 TimeoutError。代码在 `generic_tick_list=233/233,258` 时仍使用 IB snapshot=True；该 API 模式不支持 generic ticks。外层取消还可能留下内部请求任务。 | generic 字段改用有界 streaming 请求，成功、超时及取消均释放请求；补全内部 task/Future 清理，保留报价不可用时的 realtime enrichment。 |

IB snapshot/generic ticks 约束来源：[IB 官方 API 文档](https://interactivebrokers.github.io/tws-api/md_request.html)。具体三个原候选超时没有保留 IB 原生拒绝码，因此能证实请求模式错误，不能把每次外部超时都归因于该错误。

初次排查主机约使用 7.2/7.7 GB 内存、2 GB Swap 全满，同时运行四个云端研究 worker；Strategy SPEC 瞬时 CPU 约 82%。这是额外资源压力证据，不能仅凭这一采样认定所有异常均由内存引起。未调整其他研究任务或清理持久化缓存。

## 本地验证

- 交易服务针对性回归：78 项通过，包含连续多条价格、两种 IB ticker 事件路径、收到价格后仍能捕获 competing session 错误、generic snapshot 模式及超时释放、license revalidation/renewal/heartbeat、Redis pubsub 恢复、历史状态有界读取和有效 Risk/EE target。
- 行情/重连扩展回归：125 项通过。
- SDK 直接消费者：12 项通过；Cloud runtime lease/session 消费者：8 项通过。
- 扩大到包含完整 Strategy SPEC 风控测试文件的检查批次为 7 失败、156 通过；同样 7 项在原始 HEAD service.py 下复测仍失败，涉及既有 EE 校验、history fixture 和缺少 get_deployment 的启动 fixture。本次不宣称全量通过。
- 三个修改仓库 diff 空白检查通过；五个修复镜像内 SDK 导入和补丁断言通过。

## VPS 发布

备份目录：`/home/ubuntu/ati-local-runtime/hotfixes/runtime-reliability-20261015/`。

目录含原镜像 ID/引用、Compose 和 env 备份、原 IB 插件文件、构建记录、最小方法修复包及回滚 Compose。敏感配置只保留在 VPS，不复制到报告。

以原镜像为基础构建：

- `ati-backend:runtime-reliability-20261015`
- `ati-service-watchdog:runtime-reliability-20261015`
- `ati-broker-runner:runtime-reliability-20261015`
- `ati-market-data:runtime-reliability-20261015`
- `ati-strategy-spec:runtime-reliability-20261015`

`docker-compose.override.yml` 仅覆盖上述服务镜像；分阶段通过 `docker compose up -d --no-deps --pull never <service>` 切换。安装于持久化 data 目录的 IB 插件同时备份、修复，以免挂载覆盖镜像中的实现。

用户随后授权将修复提交并推送到三个仓库的 `main`。三个仓库均直接在既有 `main` 提交，无须额外分支合并。

- `ati-shared-sdk`：`78032d34715251d2b44b4ac0ca1da33d9151a9fa`。
- `algo-trader-broker-adapters`：`4a7287cad0fb4e4e40c7318c1499b07f0b9093b1`；主仓库 `adapters` 子模块引用同步到此提交。
- `algo-trader`：本记录与运行时修复、主仓库测试及适配器引用一并提交。`packages/ati-shared-sdk` 为同级仓库软链接，不是 Git 子模块，保持既有布局并在此记录 SDK 固定版本。

提交前将回归分为主仓库内置 IB 客户端测试和适配器仓库自包含测试，避免主仓库测试额外依赖插件安装。复核结果：主仓库针对性回归 74 项、SDK 12 项、IB 插件独立测试 21 项通过。

后续正式版本必须同时纳入这三个仓库的修改。正式镜像发布时应移除本次镜像 override，防止旧热修复标签继续覆盖版本升级。

## 线上验收

- 授权自动恢复 active，last_error 清空，租约续至 2026-10-15 18:16:04 UTC（10 月 16 日 02:16 北京时间）。
- MNQ `snapshot=false` 连续 12 次、间隔 2 秒采样均成功，价格源时间逐次推进；采样延迟 0.021–0.820 秒，未依靠 HTTP 快照补救。
- MNQ 活跃 latest_price stream 的 restart_count=0，MNQ 1m/5m/1h/1d、QQQ 5m 的 bars 订阅恢复。
- MNQ Risk/EE 接口 HTTP 200，返回 5 条记录；重复耗时 0.639/0.161/0.128 秒。
- 历史缓存状态接口返回 8 个 target，重复耗时 0.027/0.013/0.011 秒。
- 按原 2 秒预算直接读取 QQQ 5m、MNQ 5m/1h/1d 的共享历史摘要，分别耗时 0.025/0.001/0.001/0.001 秒。对应 count=5599/11992/1024/352；QQQ 末端为 10:30 UTC，MNQ 5m 末端已推进到 12:20 UTC。这里验证读取恢复，不把读取成功等同于每个标的历史覆盖完整。
- QQQ generic `233,258` 报价真实请求返回 200，耗时 0.527 秒，bid/ask/last/volume 有值；float_shares 未返回，未填造数据。
- 12:17:20–12:19:49 UTC 稳定窗口内，用户报告的六类异常均未复发；行情、SPEC、Risk、API、Screener 无新增 WARNING/ERROR。Broker 另有两条原已存在的 `BROKER_ACCOUNT_IDENTITY_MISMATCH`（`Failed to persist active broker account fund snapshot`），属于独立的账户绑定身份问题，本次没有改写账户绑定来绕过校验。
- Strategy SPEC 稳定期 CPU 采样为 0.32%。这些是有限观察窗口结果，不代表未来外部网络或数据权限故障不会发生。

## 回滚

在 VPS 运行目录，先恢复 `backup-plugin-client.py` 到 `data/broker-plugins/algo_trader_broker_adapter_ibkr_paper/client.py`，再用备份目录的 `rollback.compose.json` 替换 `docker-compose.override.yml`，逐个重建上述五个服务。回滚镜像标签均为 `ati-<服务短名>:pre-runtime-reliability-20261015`。不应整体恢复 env 覆盖后来其他设置。
