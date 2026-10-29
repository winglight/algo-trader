# VPS MNQ 重复拒绝平仓修复（2026-10-29）

## 原因与证据

订单 458 于北京时间 2026-10-29 00:55:20 请求 BUY 2 平掉 MNQZ6 的空仓，始终停留 `Submitted`，没有券商订单号、永久号或成交。它关联入场订单 456、457，并占用了全部 2 手平仓额度。459–522 共 64 笔后续退出请求因 `close_quantity_already_filled_or_reserved` 被本地 Orders 拒绝。

运行配置启用了 `ORDERS_OPTIONS_DISPATCH_ENABLED=true`，自动初始化空股票资金政策集。`ConfiguredCashPolicies` 仅覆盖股票，却被用于期货平仓：真实只读重放可复现原生账号与受控账号标识不一致的 `EXECUTION_TARGET_CHANGED`，以及使用当前受控上下文时的 `EXPOSURE_ESTIMATE_UNAVAILABLE: Configured cash policies cover stocks only`。账户还存在持久化准入围栏，普通期货写入同样被拒绝，原生受控执行器只覆盖股票和期权。

Orders 在持久化待发订单后捕获 `OptionDomainError`，只抛回调用方，没有将确定未发送的订单写为 `Rejected`，导致平仓额度永久保留。Risk 又将返回的 `Rejected` 计为成功提交并输出 `exit.order.submitted`，使故障表现为持续重试和大量拒单。

458 创建时的完整原始异常日志已不在当前保留窗口，不能逐字复原它首先遇到上述哪条准入拒绝。发送前拒绝缺陷已通过代码与只读重放确认；458 没有持久化 exposure dispatch，且恢复前原生未结、已结及创建后的执行查询均无其匹配记录。没有将缺失券商订单号单独当成未发送证明。

## 修复

- 配置化股票准入仅将明确 `reduce_only`、`CLOSE` 的 FUT 请求路由到原生减仓验证；已有持久化准入不得改走普通发送路径。其他期货请求继续受现有政策限制。
- Runner 在原有写入锁内核实选中账户和当前 profile，并读取原生未结订单与仓位。仅允许具有精确合约 ID、正确方向、正整数数量的期货市价平仓；数量不得超过原生持仓扣除同方向未结订单后的余额。缺失身份、快照失败、采集超过 5 秒、仓位归零或方向改变均阻断。账户开仓围栏保持有效。
- Orders 只有在未开始发送、无持久化准入、且不是未知发送结果时，将准入异常落为拒绝并清除进程内在途标记。未知发送、已持久化资金权威与 delivery 恢复路径继续保留原语义。
- Risk 将零成交终态回执记录为 `exit.order.rejected` 和阻断计数，不计成功提交，不向 Order Runner 确认已提交。历史订单记录保留。

## 验证与部署

本地 277 项扩展回归、77 项 SPEC 退出回归通过，覆盖数量边界、取消与部分成交、并发提交、未知发送保留占额、持久化恢复、账户/合约隔离、原生围栏和服务导入边界。`check_service_imports.py`、`git diff --check` 通过。

额外完整 SPEC 测试中有一条未改动 API 的响应文案断言不匹配：实际 `order scope unavailable`，期望 `order scope verification unavailable`；两者均为 503 且未泄露作用域。未修改该无关接口；其余 77 项通过。

基于 VPS 当时运行的 0.1.78 镜像制作最小补丁，保留其他源码。镜像内 Orders 99 项、Risk 62 项、Runner 29 项，共 190 项通过。Risk 测试改为从共享 SDK 导入协议，未向生产镜像加入其他服务实现。

已激活：

- `ati-mnq-orders:20261029`
- `ati-mnq-risk:20261029`
- `ati-mnq-runner:20261029`

三个服务的 HTTP `/healthz` 均通过。Compose override 持久化上述三个镜像。备份和激活脚本位于 VPS `/home/ubuntu/ati-local-runtime/hotfixes/mnq-rejection-20261029/`；原镜像以 `ati-mnq-parent-{orders,risk,runner}:20261029` 保留。激活前校验源码哈希与镜像身份，失败自动恢复原 override。回滚时依据 `override-before.json` 恢复原 override，再仅重建这三个服务，不覆盖 `.env`、订单或仓位数据。正式发布应纳入源码并清理热修复镜像覆盖。

重启窗口曾出现 Market Data 连接失败及 SPEC 超时；原生 watchdog 恢复行情服务后，实际探测两个服务健康和 SPEC 接口均返回 200，退出恢复。未修改行情服务或将启动告警视为成交证据。

## 实际恢复结果

北京时间 **09:20:10**，重新验证无原生匹配订单、无成交、无 exposure dispatch 且原生 MNQ 仓位为 -2 后，通过系统 `/orders/cancel` 将 458 转为 `ApiCancelled`，保留恢复理由，解除孤立占额。未直接改数据库订单状态。

北京时间 **09:20:25**，原策略 `protection.staged` 自然再次触发，报价 29714.75 越过存储止损线 29703.5。系统自动生成订单 **523**，BUY 2 MKT；**09:20:27** 最终成交：

- `ibkr_paper`，券商订单 **173572**，永久号 **778213163**。
- `status=Filled`、`broker_native_status=Filled`，累计成交 2，剩余 0，均价 **29705.75**。
- 原生执行两笔，各 1 手，价格 29691.0 与 29720.5；累计均价与订单一致。
- 09:22:15 后的 Account 原生刷新确认 MNQ=0、QQQ=0；券商未结订单为空。
- 恢复后最新订单为 523，无新增同类拒单；历史 459–522 保留审计。

这是当前 PAPER 账户已有策略自然触发的自动平仓，未手工创建平仓订单。本修复恢复受原生仓位约束的期货平仓，不新增期货开仓资金政策，不移除现有账户准入限制。

本地证据在工作区 `output/mnq-rejections-20261029/`：运行前订单、代码、镜像构建与回归日志、激活/恢复记录、最终订单及原生执行与仓位证据。源码修改未提交或推送；工作区原有 adapters 差异未改动。
