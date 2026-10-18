# Rolling Volume Profile runtime 修复（2026-10-15）

目标：`Rolling Volume Profile Failed Auction Rotation Strategy`，MNQ，deployment 16、package 9、version 24。用户报告北京时间 21:47:37 的 `workflow.evaluated` 失败。本文北京时间为 UTC+8，原始数据证据使用明确标注的 UTC。

## 根因与修复

### 1. 同一周期的别名被误判为不同周期

SDK `volume_profile._timeframe_seconds` 先比较原始 timeframe 字符串，再解析周期。历史 source 补入 `5m`，实时记录保留 `bar_5m`；1m/bar_1m 同理。真实 source 混用合法别名，复现用户错误。

使用已有 `normalize_workflow_timeframe_token` 后再判断周期一致。真正混合周期、缺失或非法标记仍拒绝。没有改动价格分布算法、策略窗口或质量策略。

### 2. 历史请求边界截断 K 线，却被持久化为完整历史

券商请求结束在一根旧 K 线中间时，仍返回那根不完整的记录。直接请求到 2026-09-14 13:21:15 UTC，原生 13:21 的一分钟记录仅有 volume=158、close=29187.25；完整一分钟为 volume=874、close=29197.5。旧逻辑会将部分记录写进缓存，之后仅根据经过的墙钟将其视作已闭合。

`MarketDataService.fetch_direct_bars` 对日内 chunk 向前重叠一根、内部结束向后扩展一根，同时限制在调用者的整体 end 和实际当前时间内；仅接收开始、结束均在实际请求覆盖内的完整记录。最终窗口不暴露未来数据；日线与日历周期路径保留。

### 3. 实时流过早闭合，按时间戳去重丢失最终成交量修订

适配器曾允许提前 1 秒将 K 线视为闭合，并忽略同一 timestamp 的后续更新。改为到实际闭合时刻才可发布，按完整数值去重，允许同一已闭合 K 线的数值修订继续传递，并防止时间倒退。

行情收盘确认此前遇到相同 watermark 也跳过，现允许精确历史请求校正同一根记录；只跳过已落后于当前 watermark 的记录，避免回退最新 K 线。

### 4. Feature Row Merge 丢失主输入的周期与闭合时间

前面错误修复后，完整工作流继续报 `Feature end/timeframe has conflicting values`。`feature.row_merge` 仅保留 join keys 和显式特征投影，丢失主输入的 end/timeframe。后续 computation transform 使用触发事件的 1m 周期重建本来属于 5m 的行；5m 触发时又可能重建成与 bar_5m 不同的标签。

Row Merge 现在保留主输入的周期、开始/结束、可用时间及闭合状态等行时钟元数据。显式投影规则及真实特征值冲突校验保留。新增用另一周期触发时，merge → transform → signal 的完整回归。

## 数据恢复

- 2026-09-14 12:49–20:59 UTC 缺少 491 根 1m，影响 99 个 5m 桶。通过现有 `/market/historical` 安排券商后台回填，查询窗口由 9 根增至 500 根。
- 同合约 MNQZ6（conId 815824267）原生 1m/5m 对账，确认缺口前 12:48、回填边界 13:21，以及 10 月 15 日 13:33、14:35 UTC 的旧 1m 缓存存在陈旧或部分 OHLCV。逐次备份并从原生 OHLCV 恢复。
- 使用 Redis WATCH/MULTI 按 timestamp 定位，并保护列表索引的并发变化；保留原元数据，没有合成成交量或从 5m 倒推 1m。
- 手工诊断的一轮请求结束时间曾领先实际收盘，短暂取到尚未闭合的尾部记录。已在实际收盘后重新请求并恢复，核对脚本改为按实际时刻向下取已闭合边界。
- 最终请求结束 2026-10-15 15:00 UTC：最近两小时 120 根 1m、24 根 5m 原生 OHLCV 全部相互对账通过，缓存无需进一步修改。

保留 `require_complete`、coverage=1.0、volume tolerance=0.01%、rolling 78/minimumPeriods 78、includeCurrentAnchorBar=false，没有调整交易规则。

## 验证与实际恢复

- SDK 相关测试最终 93 通过。包括别名数值和 artifact 等价、无效周期拒绝、Row Merge 时钟保持、完整 Volume Profile → transform → state machine → signal 链路。
- 固定 golden 数据对比 research/backtest/simulation/paper/live/replay 六种模式 × 1m/5m 两种触发，特征值、状态和信号一致。修正两个旧 fixture 中已废弃的 runtimeSpecs.orderSpec 字段，使此前卡在 schema 验证的完整链路测试实际执行。
- 适配器独立包测试 23 通过，运行时仅提供公开 Broker SDK 包路径，主应用实现不可导入；1m/5m 半秒提前闭合拒绝、相同值去重及最终修订回归通过。
- 主仓库行情历史边界、流恢复、任务调度与导入边界测试最终 129 通过。
- 主仓库更广的 signal DSL/导入测试为 56 通过、1 失败；Cloud workflow/research 直接消费者为 157 通过、39 失败。在旧 Row Merge 模块上分别重放，失败集合完全相同。属于既有 fixture/schema/DSL 兼容问题；没有修改 Cloud 当前其他任务文件，也未宣称全仓测试通过。
- 原先的 Volume Profile 真实输入只读重放已完成：12,021 根 anchor、50,000 根 distribution，9,921 根 ready，最新行 ready=true。
- 发布后自然 `workflow.evaluated` 已 completed：15:00、15:01 UTC 的 1m 触发连续完成；最后成功/处理游标分别为 1m=15:01 UTC、5m=15:00 UTC。未手工注入交易触发或提交测试订单。
- Broker Runner、Market Data、Strategy SPEC 全部 healthy；VPS 可用内存约 2.2GB。

以上证明修复后的固定样本语义一致和当前线上工作流恢复，不代表所有已有研究结果已重新认证。既有研究任务需要以其实际代码版本、数据快照、异常与 Gate 记录逐项核对，再比较修复前后的特征、信号及成交；本次没有启动付费研究任务，也没有将旧结果改写为通过。

## 提交、部署与回滚

所有代码直接在 main 提交并推送：

- SDK 周期别名：`cf948993bc380ed8ebfe5ed3f9e0eca0ca30711f`。
- SDK 主行时钟：`6a28f5e`。
- Adapters 实时最终修订：`95c462c1ebe58428115344abc5deb92e2665d16b`。
- 主仓库历史边界：`8b27c8069`；实时收盘校正及 adapters 子模块更新：`92012a6ec`。

SDK 通过既有 symlink/named build context 引用，不是子模块；frontend 本次没有改动。

最终镜像：`ati-market-data:volume-profile-finalization-20261015`、`ati-strategy-spec:volume-profile-row-clock-20261015`。SPEC 在实际 QQQ signal visibility 镜像基础上叠加 SDK 方法修复，Market Data 在 SOXS 修复镜像基础上逐步叠加；保留其他服务修复和并行工作。

Broker 适配器实际加载自持久化目录 `/home/ubuntu/ati-local-runtime/data/broker-plugins/algo_trader_broker_adapter_ibkr_paper/client.py`。对该插件应用相同的精确方法片段修复并重启 Broker Runner，未用镜像中被挂载覆盖的副本冒充发布。最终插件 SHA256=`eabe5f37889a0c1101ab5461f3b75e2cb9e9200221938bbcea1b9e714e214146`。

备份目录：`/home/ubuntu/ati-local-runtime/hotfixes/volume-profile-timeframe-20261015/`。包含各阶段镜像 ID、配置、精确补丁、构建日志、原生数据、事务恢复备份和只读验证脚本。

- 最终发布前配置：`backup-applying-finalization-docker-compose.override.yml`；插件：`backup-applying-finalization-ibkr-client.py`。回滚只还原相应服务镜像引用/插件并重建或重启受影响服务，勿覆盖并行任务的新配置。
- 较早 `backup-current-docker-compose.override.yml` 保存 QQQ 基线；初次更老的 `backup-docker-compose.override.yml` 不应覆盖后续 QQQ 修复。
- 数据逐次备份为 cache-repair / sept14 / final / recent / confirmed / closed 等 JSON。回滚记录必须按 timestamp 重新定位并使用事务；运行中的列表索引会变化，不能直接复用备份 index。


## Studio / 交易系统统一发布

用户进一步要求 runtime 修改在 Studio 与交易系统中统一。修复均落在同一共享 SDK 与明确的数据 owner 中，没有维护两套策略算法。

- SDK main：`e8ff9d0aa820fe7011cfd6bfab86d1f17d7a862e`。新增 `market_history_bounds`，统一日内券商请求的完整 K 线边界判断；本地交易历史读取和 Studio 的 IBKR ETF/期货导入共同调用。日线与其他日历周期保留各自会话规则。
- Cloud PR [#57](https://github.com/winglight/ati-cloud/pull/57) 已合并 main，merge commit=`86592edf87887d07da6b0039791b6871a15738e5`。Cloud 改动在独立分支与隔离 checkout 完成；原工作区并行研究重构不在该 PR 中。
- Studio 信号缓存 key 加入进程冻结的 `workerRuntimeVersion`，版本号升至 24。执行代码/SDK 改变会生成不同 key，避免升级后复用旧语义信号；既有研究报告及资格状态未改写。
- 固定 SDK golden fixture 通过 Studio 真实 `StudioBacktestRunner._try_compute_full_workflow_signal_rows` 与 `StudioSimulationRunner._compute_strategy_replay_signals`，并与 canonical runtime 比较特征轨迹及信号。canonical/mixed period aliases 两种情况均通过；缓存身份回归通过，共 3 项。
- Studio IBKR ETF/期货 1m/5m 闭合边界及原测试共 11 项通过；现有 signal-cache/full-workflow 19 项通过。部署后在实际 `cloud-strategy-studio-worker-1` 再运行上述两种 replay parity fixture，通过。
- 正常部署入口 `~/deploy_update.sh --runtime-sdk-only --cloud-revision ... --sdk-revision ...`，增加 idle/queued-job 前置门禁、固定 main SHA、失败恢复启动及 worker 进程指纹核对。15 项部署脚本相关回归通过。没有启动付费研究任务。
- Cloud 与 SDK 工作区均 clean、main，分别 fast-forward 至固定提交；通过标准入口更新 Studio/data 并重启原有 worker。Cloud main 合并时包含并行 browser-session 更新；本次执行更新的容器为 Studio/data/原有研究 worker。辅助站点和 worker 容量配置沿用现状。
- 交易 SPEC/Market Data 镜像通过 SDK named build context 嵌入完整同一 SDK source。`algo-trader-strategy-spec`、`algo-trader-market-data`、`cloud-strategy-studio-service`、`cloud-strategy-studio-worker-1`、`cloud-studio-market-data` 的 313 个 SDK Python 源文件 manifest 全部一致：`4568eac291a50d7044789ded582fd3a83bee4154b32790e57fe540030d64eed6`。
- Studio 主服务与实际 worker 的进程冻结 runtime 指纹相同：`sha256:113aa5f1838910dc61aa4be53141c57d193dc41e65abb65e57840a6b578b1e6b`。指纹来自新启动进程，不以磁盘文件变化冒充旧进程已升级。

### 闭合记录持续校正

统一发布后的连续复核抓到发布前的两根旧记录：15:00 UTC 的 1m 缓存 volume=6154，券商最终值=6358；15:25 UTC 的 1m 缓存 volume=4051，最终值=4368。严格 profile 校验再次阻断了工作流，不能用首次 completed 宣称持续运行已经稳定。

行情 owner 的收盘确认现在请求至少最近 30 分钟的原生历史（此前直接复用 stream duration，最少为一天），并同步更新已闭合记录的 authoritative history 与内存历史。更旧记录的修订不移动实时 watermark，也不将旧 bar 重新送入 streaming handler。原生当前未闭合尾部仍被排除。

启动预热使用固定请求结束时刻并丢弃未闭合尾部，防止缓存预热稍后将部分 K 线当作完整历史保存。线上旧 bootstrap 的调用格式与 main 不同，使用 AST 定位精确修改请求边界与过滤部分，保留其他运行修复。

主仓库统一入口/共享历史调用提交：`caebf0f24`；闭合历史修订与预热过滤：`f34df6fbb`；最终 30 分钟窗口：`f99a56ff3`。最终镜像为 `ati-market-data:sdk-parity-confirmation-race-20261015`、`ati-strategy-spec:sdk-parity-20261015`，SDK 仍为上述同一 e8ff9d0。

统一发布备份与验证记录位于 `/home/ubuntu/ati-local-runtime/hotfixes/runtime-sdk-parity-20261015/`：原镜像 ID、逐阶段 Compose 配置、最小补丁、build 日志、SDK manifest、原生数据只读核对与恢复备份。Cloud 正常部署记录另位于 `~/deploy-logs/` 与 `~/.local/state/ati-cloud-deploy/runtime-sdk-revisions`。

### 最终调度根因与持续运行复核

收盘确认还存在一个调度竞争：实时 close push 通常早于 1.2 秒保护延迟到达，`_schedule_bar_close_confirmation` 将尚未执行的、已经到期的确认任务取消并改约下一周期，造成原生历史校正不执行。现在保留已到期且未完成的任务，由其 finally 安排下一次；新增真实 asyncio 时序回归，确认 push 到达保护期时任务仍执行且只执行一次。提交 `c0a6f64a4` 已推送 main。

调度修复上线后，没有再手工写 Redis。发布前 15:25 UTC 的旧记录由正常行情 owner 纠正。最终只读核对截至 2026-10-15 15:55 UTC 的原生最近两小时 120 根 1m / 24 根 5m，OHLCV 与缓存零差异，两个周期的原生成交量完全对账。

自然 workflow 事件：1m 15:58 UTC 的任务 completed，5m 15:55 UTC 的任务 completed；lastProcessed/lastSucceeded 对应游标均已推进。这分别是北京时间 2026-10-15 23:58 / 23:55。15:55 的首次跨周期输入曾被严格质量检查拒绝，数据 owner 校正确认后自动重算完成；保留该失败事件，没有降低成交量容差或改写审计历史。本文只证明当前自动恢复与固定样本运行一致，不承诺未来外部行情永不出现待校正状态。

最终阶段测试：SDK 93 通过、交易系统相关 129 通过、部署入口 15 通过、Studio IBKR 11 通过、Studio replay/cache identity 3 通过、现有缓存/完整工作流 19 通过；更广的既有失败与原研究结果未重认证的限制仍按前文披露。

最终 Market Data image=`ati-market-data:sdk-parity-confirmation-race-20261015`；SPEC image=`ati-strategy-spec:sdk-parity-20261015`。两者仍包含同一完整 SDK e8ff9d0，其他消费者的 SDK manifest 与 Studio 冻结 runtime 身份见前文。
