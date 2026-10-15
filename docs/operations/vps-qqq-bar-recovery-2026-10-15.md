# QQQ 5m 订阅收到 push 但未处理闭合 bar（2026-10-15）

## 现象与根因

用户指定策略 `QQQ Noise 100-share risk-consistent research - QQQ`，对应 deployment 43、version 27。排查时 deployment 仍为 running，心跳持续更新，但没有 lastProcessedBarTimestamps；订阅最后一次 push 为 12:16:57 UTC，缓存停在 12:15 UTC。

这不是单纯的 UI 文案问题。两处恢复逻辑一起阻塞了处理：

1. Strategy SPEC 明确请求 `bar_use_rth=false`。Market Data 的 `_run_bar_stream`、闭合 bar 确认、健康检查、watchdog 和持久停滞升级却统一调用默认 RTH 的市场日历，QQQ 盘前流进入暂停，watchdog 也不恢复。
2. Broker 历史缓存记录只有开盘 timestamp 和 OHLCV，没有直播记录的 `is_closed/end`。补跑入口 `_load_pending_closed_cached_bars` 要求显式 `is_closed=True`，将可根据时间证明已闭合的缓存全部丢弃。启动历史检查遇到超时后，策略虽存活却无法从缓存补跑。

## 修复

- 时段检查增加 `extended_hours` 参数，仅 K 线路径按实际订阅 `resolved_bar_use_rth` 传入；普通 RTH 订阅仍等待常规时段，其他 stream 的既有时段行为保留。
- 统一通过已有 `_closed_workflow_bar_end` 判定闭合。缺失闭合标志时使用开盘时间加 interval，显式 `is_closed=False`、未来闭合时间、无效边界仍拒绝；沿用 CME 日线交易日边界语义。
- 已处理游标仍使用 bar 的结束时间，不重复处理相同闭合 bar，也不从上一根 bar 合成缺失的下一根。
- 相应旧测试 fixture 改为明确的开盘 timestamp 与闭合游标；未闭合 fixture 显式标记 false。

未修改本策略的交易数量、规则、账户绑定、部署版本或交易时段配置。没有手工创建或提交订单。

## 验证

- 新增 QQQ session/cache/wakeup 场景 8 项，以及 3 项既有闭合安全回归，共 11 项通过。
- 包含完整行情恢复、watchdog 和 Strategy SPEC 风控测试文件的批次：248 通过、6 失败。6 项为前轮已在原始 HEAD 复现的 EE/schema、history fixture 与 startup repository fixture 失败；不宣称全量通过。
- 本地编译、diff 空白检查及两个镜像的导入/补丁校验通过。
- 线上 deployment 43 在 12:54 UTC 恢复计算，lastProcessedBarTimestamps 和 lastSucceededBarTimestamps 都推进到 `2026-10-15T12:50:00+00:00`（08:50 ET），工作流返回 completed。
- 实时订阅诊断返回 active、reasonCode=null、processedUpdateDue=false、historyUpdateDue=false、processingLagSeconds=0；QQQ bar 流重新收到 push，restart_count=0。
- 后续 08:55 ET 收盘点继续通过：12:55:01 UTC 收到 push，12:56:11 和 12:56:21 UTC 复核时成功/处理游标均为 `2026-10-15T12:55:00+00:00`，与最新闭合 bar 一致，订阅保持 active、处理延迟为 0。恢复发生在常规开市前，验证了 ETH 路径。

## 发布与回滚

在先前 `runtime-reliability-20261015` 修复镜像上仅叠加本次变更。先更新 Market Data，待 API 健康后再更新 Strategy SPEC。

- `ati-market-data:qqq-bar-recovery-20261015`
- `ati-strategy-spec:qqq-bar-recovery-20261015`
- 备份目录：`/home/ubuntu/ati-local-runtime/hotfixes/qqq-bar-recovery-20261015/`。

目录包含前一版 Compose override、原镜像 ID/引用、最小补丁与构建日志。回滚时恢复该目录的 `backup-docker-compose.override.yml`，在 runtime 目录仅重建 `market-data-service strategy-spec-service`。此前三个其他服务的修复保留。正式镜像纳入本补充修复后再移除相应热修复 override。

用户要求同步提交合并；本补充修复直接在 algo-trader 的既有 main 提交并推送。适配器与 SDK 无新增变更，主仓库保留先前已推送的 adapters 引用。
