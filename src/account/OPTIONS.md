# Account 期权证据边界

`/internal/options/v1/accounts/{account_id}` 是独立内部接口。旧 `/account` 和 `/positions` 响应保持兼容；OPT/FOP/BAG 不进入旧 symbol 报价或旧 EE。

已实现 `GET capabilities`、`POST snapshots`、`GET positions`、`GET lifecycle-events`、`GET fees`、`GET reconciliations/{checkpoint}`。读取严格绑定 broker/environment/account/profile/generation；查询中的 `execution_target` 是 JCS `[broker,environment,account_id]` 的 SHA-256。持仓分页游标绑定 checkpoint 与过滤条件，数据变化后必须重新查询。

新接口始终验证服务身份，不继承旧服务的匿名访问设置。部署通过 `ATI_OPTIONS_SERVICE_TOKENS` 注入 JSON 映射，键为服务名，值为每个服务独有、至少 32 个可见 ASCII 字符的随机凭据。不得提交真实凭据。此 Account API 只接受 `options`、`risk`、`orders` 的 Bearer token；角色由凭据决定，调用者不能用 header 自报身份。未配置时返回 `SERVICE_AUTH_UNCONFIGURED`，没有默认口令。

`AccountServiceResources` 提供 `option_broker_evidence` 与 `option_orders_ownership` 两个独立端口，均通过服务 HTTP 客户端实施，不导入另一个服务的 repository。前者检查当前执行目标、读取明确的权限和 broker 净持仓；后者读取 Orders 已归属 lots/checkpoint。收集前后都校验当前目标。`POST snapshots` 仅接受 context、refresh 和完整性/时效要求，不能上传余额、持仓或归属事实。

数据库启动时装配 `OptionAccountRepository`。当 `ATI_OPTIONS_SERVICE_TOKENS` 含显式 `account` 凭据时，应用装配 `RunnerAccountEvidence`，使用已有 Runner URL 配置、独立 HTTP 客户端和该凭据；只在新期权 API 被调用时读取，不增加旧股票后台请求。关闭应用时释放客户端。已注入的 evidence port 保留优先级。

Runner `/account/permissions` 和 `/account/state` 使用精确 typed account DTO，保留原生购买力字段、完整合约、绑定、原始成本值/单位、raw ref/hash、逐持仓时间和活动 correction lineage。Account 归一化成本并比较 Orders 已归属证据；无法精确表示的均价不舍入，调整/非支持合约转为 unresolved 并保留数量与原始引用。期权开放订单必须出现在认证 Option Orders ownership 的 `owned_order_refs` 中，否则返回 `unowned_order_refs` 并阻断；broker 本身不能声明策略归属。IB 全账户订单下载须先按实际资产和原生终态分类，明确非期权委托不参加期权订单归属比较；完整原始下载和券商资金占用继续保留。未能确认资产的组合委托仍明确报告缺口，不静默丢弃。Risk 拒绝结果保留具体阻断原因，不把所有问题都解释成等待资金刷新，也不要求独立手动账户对账。

Alpaca 账户读取已采集原生行权、指派、到期活动，并按完整 activity ID 关联独立 OPTRD 交割。原生日期使用 `effective_date`，此时 `effective_at=null`；不从日期或活动 ID 构造经济发生时刻。时间精确的旧活动仍使用原字段，序列化不增加空日期字段。Account 生命周期表允许空 effective_at，日期保留在原始 JSON 证据内；安装 SQL 包含对应升级。

Runner 先持久化原始活动页、合约资料及关联记录证据，再返回标准化结果。Account 快照分页收集活动后获取最新资金/持仓；没有分配的交割继续阻断，空页不会清除已存活动。页面结束仅表示读取结束，成交、费用、生命周期来源完整性与 Orders 归属仍由后续对账确认，不因读取成功自动变为 complete。

Account 通过既有 Redis 服务发现的 `orders` 注册项装配共享 `OptionOrdersClient`，使用显式 account 凭据调用 `GET /internal/options/v1/ownership`。保留注入端口优先级；启动和发现仅绑定客户端，用户调用新期权 API 后才查询归属。发现不可用不会回退到静态地址或合成空归属，关闭应用时释放自建客户端。Orders 在稳定账户锁内核验唯一成交、lots、关闭分配和原生订单原始关联证据，并比较 Runner 当前 journal head；运输积压、未处理/隔离事件及未知订单会进入 quality reasons，继续阻断 Account 对账。

原生开放订单通过 Broker SDK `NativeOrderReference` 传递完整 native session key 与 order ID；Account 使用共享 `native_order_reference(target, session_key, native_id)` 转成 `order_ + SHA256(JCS([stable_account_key,native_session_key,full_native_order_id]))`，与 Orders 从原始关联证据产生的引用一致。Alpaca 的 namespace 为 `ALPACA_ORDER_UUID`；IB 原生会话属于订单身份，profile/generation 不参与金融订单引用。单独 client reference 或裸订单号不能证明归属。Orders 当前不分配 lifecycle revisions，相关数组保持空，因此指派与交割继续进入审核。

Alpaca 已接入原生账户资金、期权持仓和开放订单读取；IB 映射仍待完成。缺失能力或来源会明确拒绝，不退回旧浮点账户 API，也不合成空仓。尚未实现异步 `POST reconciliations` 任务入口，其任务 journal 随后续 Orders/runner 接线交付。

证据表及 SQL 升级入口在 `data/algo_trader.sql`；公共安装仓库同步相同 schema。快照、活动修订、checkpoint 和 outbox 在同一事务中提交。活动金融身份排除 profile/generation，乱序更正会阻断完整性直至前序到齐，外部 lot 和交割不会自动分配给组合。

新增 `option_account_broker_observation` 保存未合并生命周期历史的原始 typed broker 观察与 hash，观察身份绑定完整执行 context 和 broker snapshot ID。同一原始观察可配合更新的 Orders 归属或权限形成新的 Account collection；collection ID 为全部输入 hash，完全相同的重放仍返回原 checkpoint。同一 scoped broker ID 改变内容仍拒绝。旧安装的 checkpoint 与完全相同重放继续可读；旧行未单独保存原始观察，重新组合新归属时要求新的 broker snapshot ID，不猜测历史原始输入。

开发验证使用显式 `ATI_OPTIONS_TEST_DB_URL`，数据库名必须以 `ati_options_test` 开头。API fixture 与 MariaDB 验证不属于券商 Paper/Live 认证。

现金成交入账依据：Alpaca 在刷新资金前读取原生 FILL 活动，并用同账户原生订单核对股票资产、方向和精确数量/价格。完整 activity ID、执行 UUID 候选、订单/资产 ID、时间及两份原始字节 hash 随 `cash_executions` 保存在 Account 快照中。Risk 逐笔匹配 Orders 已保存执行后才允许消除重复现金预占；仅有更新的快照时间不足以证明入账。该字段缺失时保持原预占，不由账户余额差额推测成交，也不把分页读取结果声明为完整来源认证。

账户费用已接入：Alpaca 原生 USD `FEE` 经 Runner 原始字节 archive 进入 `option_account_fee`，以稳定账户、source、完整 activity ID 去重，并与 Account collection/outbox 同事务提交。保留费用子类、精确金额、原生时间或日期、可选执行引用和 raw hash。正费用/负返费来自原始现金变化的反号，不再次从账户余额扣除。后续空页不清除已保存费用，同一身份改变内容报告冲突，不能静默覆盖。

`GET fees?after_cursor=0&limit=100` 和 Shared SDK `OptionAccountClient.fees` 返回持久游标、账户 checkpoint、来源完整性及 `UNALLOCATED` 记录。原生执行引用仅作为候选关联，当前不据此平均分摊到 legs 或生成 Orders fee revision。`fees_complete`/`fee_quality_reasons` 独立于持仓/订单完整性；费用仍待结算时按原持仓事实判断平仓，但不能把缺失费用当零或最终绩效。实际逐笔关联、费用修订与报告结算继续原计划。


2026-10-08：原生账户快照增加独立可选 `stock_inventory`。Alpaca 复用 `/v2/positions`，IB 复用带结束标记的 positionMulti，保留原生 asset UUID / conId、USD、方向与精确股数、来源完整性/原因、观察时间及已归档集合/单项原始证据。字段缺失是未知；完整的空集合才表示所覆盖的 USD 股票库存为零；小数股数不截断。未归档或未解析来源不宣称完整。Runner DTO 经 Account 转换并随原 observation/hash 持久化，不另建可失配的库存表。

该库存仍是账户净事实，不是交割 Lot 的归属/可退出数量，也不能从交割事件的股数替代。后续指定交割 Lot 的减仓必须另行核对 Orders 最新归属、实际关闭成交与关闭预留；本次不提供退出发单或自动消费归属。原期权对账完成状态保持独立，不因新增字段缺失而假报空仓。验证复用两家券商原股票开平仓、Runner→Account HTTP 持久化及原指派更正/撤销流程。
