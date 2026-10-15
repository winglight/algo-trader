# QQQ Trading Signals 空白排查与修复（2026-10-15）

用户指定 `QQQ Noise 100-share risk-consistent research`，线上 deployment 43、version 27。

## 根因与证据

这次检查时行情与计算已经恢复，处理/成功游标正常推进到最新闭合的 QQQ 5m bar。此前的行情恢复见同目录 `vps-qqq-bar-recovery-2026-10-15.md`。

13:48 UTC 的持久化事件显示工作流 completed，交易信号节点 `spy-trade-signals` 输出 `EXIT_SHORT`，但 signal 类型事件为零。13:56:31 UTC 直接读取 `/spec/deployments/43/runtime-log-groups?limit=4`，`processing=4`、`signal=0`。

1. `execution.trade_signal_batch` 的完成事件被统一写为 runtime 类型，界面 Trading Signals 只读取 signal 类型，因此有输出却没有信号日志。
2. 运行服务的开仓路径只接受 BUY/SELL。EXIT_LONG/EXIT_SHORT 被直接 continue，既没有 signal.generated，也没有 signal.not_generated 或跳过原因，进一步造成整栏空白。
3. 工作流同时在顶层和 data.runtimeSignals 返回相同的当前信号，提取器重复追加，因此一次退出观察被统计成两条。节点自己的 `stats.signals=1`，workflow.evaluated 的 signalCount 却为 2。

检查窗口内实际输出是 VWAP invalidation 退出观察，不能当成 BUY/SELL 开仓信号。保存的策略还要求指定半小时决策点及价格突破。修复日志可见性不等于保证每个决策点都有开仓或成交。

## 修复范围

- 交易信号批次节点完成事件写入 signal 分组，HOLD/零信号决策也可诊断。
- 日志读取兼容旧 runtime 事件，按 nodeType 识别自定义节点名称；不修改已有数据库记录，也不把历史观察改成 signal.generated。
- 不支持的开仓动作明确记录 signal.ignored、原始信号、原因和 orderSubmitted=false；EXIT 不经该分支转换成开仓订单。
- 当前 runtimeSignals 去除顶层/data 的相同副本，保留同一时间的不同动作；历史 signals 不回退成当前信号。

交易规则、数量、账户、绑定和已启用的退出策略没有变更。本次没有手工创建订单，也没有实现新的原生退出执行通道。

## 验证

- 信号归类、旧日志兼容、紧凑/完整响应、EXIT/未知动作不下单、重复提取、既有日志路径：26 项通过。
- 运行事件 repository：6 项通过。
- 完整 runtime_risk_gate 文件：142 通过、6 失败。全部 6 项在修改前 HEAD 的 service.py 下复现，涉及 EE target/schema、history fixture 和 startup repository fixture；不宣称全量通过。
- Python 编译和 diff 空白检查通过。
- 镜像无网络导入/信号契约检查通过；容器健康检查通过。
- 14:00:56 UTC，线上相同日志接口返回 `signal=4`，可见真实的 EXIT_LONG/EXIT_SHORT、原因、标的和 signalCount=1，验证旧日志读取兼容。
- 14:05:43 UTC（北京时间 22:05:43），deployment 43 仍 running，成功/处理游标均推进到 `2026-10-15T14:05:00+00:00`，无 runtimeBlockingError。14:05:12 新产生 signal 类型的 `workflow.node_completed`，输出 EXIT_SHORT，原因 `features:vwap-invalidation-short`；14:05:18 记录 signal.ignored 和 orderSubmitted=false。API 正确返回这两条新记录。
- 新一轮 workflow.evaluated 的 signalCount=1，修复前同类周期为 2，验证重复计数已修正。这一真实闭合 bar 验证了修复后的处理与新信号日志，不代表 BUY/SELL 开仓或成交验证。

## 发布与回滚

仅更新 Strategy SPEC 服务，基于原 `ati-strategy-spec:qqq-bar-recovery-20261015` 叠加为 `ati-strategy-spec:qqq-signal-visibility-20261015`。

线上源码曾经过 AST 格式化，与本地文本不同。发布前对 5 个修改方法逐个核对 Python 3.11 AST SHA256，确认原逻辑与 HEAD 一致后替换；其他方法和此前行情修复保留。

备份、构建脚本和日志位于 `/home/ubuntu/ati-local-runtime/hotfixes/qqq-signal-visibility-20261015/`。该目录的 `backup-docker-compose.override.yml` 保存更新前的 override。回滚应只恢复 strategy-spec-service 的原镜像并单独重建该服务；如果此后有其他 override 修改，应保留这些修改。

本修复随代码、回归测试和本记录一起纳入 main。后续正式镜像发布需要包含本修复并更新热修复 override，防止旧标签覆盖版本升级。
