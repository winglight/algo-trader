# VPS QQQ ETH 止盈修复（2026-10-28）

## 原因

QQQ 持仓 100 股，均价 719.270003，TP 723.270003，截图标记价 724.29。退出引擎已在北京时间 20:14、20:20、20:23 触发止盈，但执行队列默认使用美股 RTH 日历，三次均返回 `market_closed`，提交订单数为零。

生效部署 43 的 5m 订阅没有显式 `barUseRth`，按现有 Strategy SPEC 订阅逻辑默认 ETH。运行注册只在“不隔夜”规则启用时传递特定交易日历，普通止盈没有收到时段选择；Risk 的行情订阅清理同样仅按 RTH 判断。除此之外，普通退出默认生成 MKT，SDK 请求也没有 `outside_rth` 字段，仅放开日历不足以保证 ETH 执行。

## 修复

- Strategy SPEC 注册携带每个标的的 `exitMarketSessions`，从生效订阅绑定解析，保留显式 RTH、符号覆盖和既有默认 ETH。冲突不授权 ETH。
- Risk 将选中时段传给股票退出单，并用同一时段维护行情订阅。迟到的时段配置会唤醒订阅恢复，即使没有 ATR 依赖。
- SDK 保留 `outside_rth` 字段，现有 Orders API / broker request 可继续透传至 IBKR。参数含义见 [IBKR Order 文档](https://www.interactivebrokers.com/docs/tws-api/ref/order)。
- ETH 的普通股票市场退出改为 LMT：触发止盈使用 TP 门槛；其他退出使用新鲜的可执行侧报价，并按方向对齐分报价。报价失效时保留明确的阻断日志，不用旧标记价生成新执行证据。已有 Order Runner 限价保持原价。
- 原生限价 TP 目标携带 ETH 参数；RTH 期间保持原有执行方式。不扩大普通期权的交易时段，不改变策略数量或 SL/TP 参数。

## 验证与部署

本地针对性回归 205 项通过，覆盖真实 RR 决策、队列提交、Orders 请求转换、止损报价新鲜度、RTH、周末/节假日、期权隔离、保护订单生命周期、行情订阅与 SPEC 重放。生产镜像内另有 25 项通过；Risk 镜像不包含 Orders API，仅跨服务 API 导入用例跳过，该用例已在本地通过。两个仓库 `git diff --check` 通过。

以 VPS 当前 0.1.75 镜像为基础，仅替换已核对的目标方法及 SDK 请求类，保留运行版本其余代码。部署镜像：

- `ati-eth-exit-risk:20261028`
- `ati-eth-exit-strategy:20261028`

只重建 `risk-service`、`strategy-spec-service`，两者健康检查通过。持久化 Compose override 仅覆盖这两个镜像。原镜像保留为 `ati-eth-exit-parent-risk:20261028`、`ati-eth-exit-parent-strategy:20261028`。

VPS 备份目录 `/home/ubuntu/ati-local-runtime/hotfixes/eth-exit-20261028/`，含原镜像 ID、原 override 存在性与内容、补丁源码、构建和激活脚本。激活失败会自动恢复。人工回滚应恢复 `override-before.json` 中原 override（原先不存在时移除新增 override），再仅重建上述两个服务；不恢复或覆盖当前 `.env`。下次正式发布应纳入源码修复并清理这两个热修复镜像覆盖。

## 实际成交

2026-10-28 北京时间 **21:00:18**，系统收到 QQQ 723.49，自动重新触发 RR 止盈，生成订单 **455**：SELL 100、LMT 723.27、`outside_rth=true`。**21:00:20** 券商执行，后续最终回执：

- 适配器 `ibkr_paper`，券商订单 174178。
- `status=Filled`，`broker_native_status=Filled`。
- `filled_quantity=100`，`remaining_quantity=0`，成交均价 **723.55**。
- Account 13:00:33 UTC 快照确认 QQQ `position=0`；Risk 同样投影为 0。

这是已有策略自然触发的 PAPER 自动止盈，未手工下平仓单。退出日志最初的提交回执状态为 Inactive，最终成交结论取自后续原生 Filled 回执和 Account 持仓，不把初始提交状态当作成交。

启动窗口曾短暂出现 Risk 连接尚未就绪的 Strategy SPEC 失败，服务恢复后取得正确 ETH 注册并完成退出。本次不声称修复其他研究报告或审计服务告警。

本地证据目录：工作区 `output/qqq-tp-diagnosis-20261028/`。源码保留在当前工作区，未提交或推送；未修改其他并行工作产生的前端引用差异。
