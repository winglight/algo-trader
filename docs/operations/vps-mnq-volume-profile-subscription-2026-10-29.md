# MNQ Volume Profile 持续订阅告警修复（2026-10-29）

目标 deployment 16，Rolling Volume Profile Failed Auction Rotation Strategy，package 9 / version 24。下文时间注明时区。

## 原因

行情持续推送且运行时不断尝试计算，但 `workflow.evaluated` 被 `volume_profile_volume_mismatch` 拒绝。首次取证时，1m/5m 成功处理游标均停在 2026-10-28 15:15 UTC（北京时间 23:15）；最新尝试已到次日 01:37 / 01:35 UTC。因此订阅表长期显示 `live_push_unprocessed`，自动唤醒只是重复失败。

完整缓存检查发现四个不一致的 5m 区间，均在 2026-10-29 UTC：

| 开始时间 | 5m 成交量 | 1m 合计 | 差异 |
| --- | ---: | ---: | ---: |
| 00:40 | 9216 | 9082 | 1.453993% |
| 01:20 | 9062 | 8795 | 2.946369% |
| 01:25 | 6647 | 6371 | 4.152249% |
| 01:30 | 10900 | 11143 | 2.229358% |

原生 70 根 1m / 14 根 5m 对账完全一致，确认四条 1m 与一条 5m 缓存陈旧，其中一条 1m 的 high 也有修订。

运行镜像与本地代码都有同一调度缺陷：`_handle_bar_update` 用 bar 的开始时间调用收盘确认；正常闭合推送到达时，`target_close <= datetime.now(UTC)` 已成立，确认被直接跳过。现删除这个拒绝分支，让已到期的原生事件执行一次确认。保留任务去重、保护延迟、READ 不更新原生 PUSH 健康、无自主周期重约和最近 30 分钟原生历史修订机制。

## 数据恢复与部署

基于 VPS 实际运行的 0.1.78 Market Data 镜像，仅删除上述方法中的拒绝分支，构建并激活 `ati-mnq-market-data:20261029`。仅重建 Market Data；保留现有 MNQ Orders/Risk/Runner 热修复及其他 Compose 配置。激活核对原镜像与文件 SHA256，失败自动回滚。

修复启用后，近期三条 1m 陈旧记录由正常行情 owner 校正。其余 00:41 UTC 的 1m、01:30 UTC 的 5m 按已核实的券商 OHLCV 恢复；先持久化原始值与来源，再 WATCH 两个 Redis key 并 MULTI 写入，防止并发列表移动误写。保留元数据、记录时钟和历史事件，没有将历史读取伪装成实时推送。

备份、父镜像身份、最小源码差异、Dockerfile 与激活/恢复脚本位于 VPS `/home/ubuntu/ati-local-runtime/hotfixes/mnq-bar-confirmation-20261029/`。数据写入备份位于持久化 `/app/data/repairs/mnq-bar-confirmation-20261029/before-0.json`。

回滚应只恢复此次 Market Data 镜像覆盖（参考 `override-before.json`），不整体覆盖后来其他配置；父镜像保留为 `ati-mnq-parent-market-data:20261029`。已核实的券商最终行情无需随代码回滚；如需审计数据恢复，应按 timestamp 重新定位并使用事务，不能复用旧列表 index。

## 验证

- 新增 1m/5m × 1 秒/75 秒延迟的回归，旧拒绝分支下四项均失败，修复后通过。
- 本地闭合修订与调度 14 项通过；实际修复镜像内闭合修订 8 项通过。
- 扩展行情测试 117 项通过、1 项失败：`test_quiet_bar_stream_does_not_restart_on_an_interval`。恢复旧调度方法后同样失败，属于现有测试问题；未宣称全部通过。
- 编译与 `git diff --check` 通过。源代码未提交、推送。
- 北京时间 09:46 的自然 workflow 已 completed，1m 成功游标为 09:46，5m 为 09:45。没有注入交易触发或创建测试订单。
- 01:48:09 UTC 完整缓存 50,000 根 1m / 14,625 根 5m 中，所有具有完整 1m 成员的 5m 桶均通过原有 0.01% 成交量容差检查。
- 恢复后再次从券商取得 00:30–01:45 UTC 的 75 根 1m / 15 根 5m，逐条 OHLCV 与缓存零差异。
- 01:47、01:48、01:49 UTC 的自然 1m 计算连续 completed。01:50 新 5m 桶首次在 01:50:12 出现 1.284931% 的闭合量差；保持原质量阻断，正常原生确认后于 01:50:35 自动 completed，两周期成功游标均推进到 01:50。期间没有再次手工修复数据。01:51:03 全缓存检查再次零量差，5m 订阅恢复 active。这证明新闭合后的自动校正与重算链路恢复，仍可能短暂显示等待最终行情修订。
- 最终 01:52 UTC 读取确认 1m 的 01:51 计算于 01:51:25 completed，成功游标为 1m=01:51、5m=01:50。下一根 1m 计算期间订阅仍可能显示 `live_push_unprocessed`，未将该短暂状态描述为告警永不再出现。

本地运行取证、测试与恢复记录位于工作区 `output/mnq-subscription-20261029/`。没有放宽 Volume Profile 质量标准或改变策略规则。
