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

- SDK 相关测试最终 89 通过。包括别名数值和 artifact 等价、无效周期拒绝、Row Merge 时钟保持、完整 Volume Profile → transform → state machine → signal 链路。
- 固定 golden 数据对比 research/backtest/simulation/paper/live/replay 六种模式 × 1m/5m 两种触发，特征值、状态和信号一致。修正两个旧 fixture 中已废弃的 runtimeSpecs.orderSpec 字段，使此前卡在 schema 验证的完整链路测试实际执行。
- 适配器独立包测试 23 通过，运行时仅提供公开 Broker SDK 包路径，主应用实现不可导入；1m/5m 半秒提前闭合拒绝、相同值去重及最终修订回归通过。
- 主仓库行情历史边界、流恢复和导入边界测试最终 125 通过。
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
