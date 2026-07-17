# Phase 8 端到端验收与灰度启用最终实施方案

> 状态：`APPROVED_IN_PROGRESS`
>
> 日期：2026-07-17
>
> 基线：core `alpaca_adapter@761f59cc`、adapters `main@69aaa9075`、Public `main@6ba637b8`
>
> 依据：[Alpaca Paper Adapter 与 Broker 切换开发计划](alpaca_paper_adapter_development_plan.md)
>
> 审批记录：2026-07-17，人工确认“验收 Phase 7，通过；批准 Phase 8 最终实施方案及第 13 节所列真实切换、Paper 订单、故障注入和完整交易日 soak 范围”。

## 1. 审批边界

本方案只冻结 Phase 8 的正式验收范围、执行顺序、交易参数、监控阈值、故障注入、证据和回滚。
本方案已获人工明确批准。以下项目仍明确排除在本次授权之外：

- 发送、取消或修改 Alpaca/IBKR Paper 订单；
- 为消除 blocker 而平掉现有 Paper 持仓；
- 执行新的真实 adapter switch 或 recovery；
- 修改 Redis selection/gate/operation key；
- 启用 IBKR package provider；
- 默认开启灰度 feature flag；
- push、package/release、镜像发布或生产部署。

Phase 8 批准不自动授权 GHCR、Git remote、package/release 或默认开放 UI；这些仍是独立动作。

## 2. 最新基线与已知阻断项

### 2.1 已有证据

- Phase 4 已完成 Alpaca Paper AAPL 下单、取消、成交、做空/回补和 reconcile；完整交易日 soak 未完成。
- Phase 5 已完成受控切换状态机、真实 blocker 和 Alpaca→IBKR 切换；当时使用过一次显式 current-position
  maintenance override，常态开关已恢复 false。
- Phase 6 已完成 IBKR→Sim 的真实 UI 切换，未使用 override。
- Phase 7 已完成 Public 安装矩阵、真实 Alpaca 初始启动与 selector 验证；未执行 switch/order probe。
- core 默认 switch/gate/UI flags 仍为 false；Public 安装器只对明确选择的 profiles 启用对应 gates。

### 2.2 当前环境问题

保留的 Phase 7 隔离容器曾在重建时丢失隔离 network override：Broker Runner 位于 `stack`，隔离 Redis
位于 `ati-phase7-stack`。结果是 Runner 虽然 `/readyz` 为 ready，但 Redis DNS 失败，
`GET /broker/account/positions` 在发布 position snapshot 时返回 500。

这个状态不得用于 Phase 8。正式 E2E 前必须重建一个命名、network、volume 和端口都独立的干净栈，
并满足：

1. Runner、Redis、所有 dependent services 位于同一隔离 network；
2. Redis ping、service registry、selection、gate、operation store 全部健康；
3. `/readyz`、positions、open/completed orders 连续三次成功；
4. 日志自本次启动点起没有 Redis DNS、credential、connection-limit 或未解释 ERROR；
5. 不复用当前污染容器的固定 container names。

### 2.3 既有 Paper 状态

历史验收报告记录 Alpaca Paper 留有测试前既存的 TSLA 1 股持仓。正式执行时必须重新只读确认；若仍存在，
先用它验证“持仓阻止切换”，随后只有在本方案的 Paper 订单授权明确包含 TSLA 1 股平仓时才能清理。
不允许使用 position override 绕过 Phase 8 正常验收。

## 3. Phase 8 目标与不做事项

### 3.1 目标

- 证明 Sim→Alpaca→Sim 和 Sim→IBKR→Sim 的真实受控切换链路可重复且可回滚；
- 证明 AAPL、SPY 的 Alpaca Paper 下单、取消、成交、Orders DB、账户和持仓闭环一致；
- 证明 Alpaca active 时 MNQ strategy start 与 future order 在副作用前被明确拒绝；
- 证明持仓、挂单、partial fill、运行策略、切换中 order gate 均有效；
- 完成 target failure、rollback failure、`failed_manual_intervention` recovery 演练；
- 完成一个完整 NYSE 常规交易日的 IEX/connection/order/event soak；
- 收口 OpenAPI、specification、Broker Runner、Public、adapter 和运维文档；
- 输出是否建议默认开放 UI 的结论，但不自行改变默认值。

### 3.2 不做事项

- 不交易 futures、options、crypto、fractional、extended-hours 或 Live account；
- 不测试强制切换或热替换；
- 不删除旧 core IB 实现；
- 不直接操作 Docker CLI 重启运行中的业务服务；
- 不直接编辑 Redis selection/gate；
- 不为通过验收而增加 fallback。

## 4. 账户、标的、数量与交易窗口

### 4.1 账户

- Alpaca：现有 `config/broker_runner_service.env` 对应 Paper account；证据只保存脱敏 account fingerprint。
- IBKR：同一 env 对应 Paper account；Phase 8 只验证连接与切换，不下 IBKR 订单。
- 所有 credential 只通过权限受控 env/secret file 注入，不进入命令行、报告、Compose 输出或截图。

### 4.2 固定交易参数

| 场景 | 标的 | 数量 | 类型 | 目的 |
| --- | --- | ---: | --- | --- |
| 非成交取消 | AAPL | 1 股 | DAY limit，基于只读 snapshot 设置为明显不可成交价格 | Submitted→Cancelled |
| 多标的取消 | SPY | 1 股 | DAY limit，基于只读 snapshot 设置为明显不可成交价格 | ETF cancel/reconcile |
| 成交 round-trip | AAPL | 1 股 | market buy→market sell | 成交、持仓、PnL、DB reconcile |
| 成交 round-trip | SPY | 1 股 | market buy→market sell | ETF 完整闭环 |
| blocker/清理 | TSLA | 最多现有 1 股 | market sell，仅当只读确认现有 long=1 | blocker 后恢复零持仓 |
| 不支持能力 | MNQ | 1 | future request，仅做拒绝验证 | 必须无远端订单 |

不可成交 limit 价格必须在下单前根据最新 snapshot 计算并人工显示确认；禁止固定历史价格、禁止市价外
fallback。每一步只有前一步对账为零差异后才继续。

### 4.3 时间窗口

- 完整 soak 使用一个 NYSE 正常交易日 09:30–16:00 `America/New_York`；
- Paper 成交场景在 10:00–15:30 ET 执行，避开开收盘最高波动窗口；
- 2026-07-17 在 NYSE 2026 calendar 中不是休市日，候选窗口为
  2026-07-17 09:30–16:00 ET（北京时间 2026-07-17 21:30 至 2026-07-18 04:00）；
- 执行前必须再次核对官方 NYSE calendar 和 Alpaca clock，不依赖本文件日期作为运行时真值；
- 若市场关闭、halt、数据 entitlement 异常或标的不可交易，当日终止，不自动改用其他标的或时段。

## 5. 串行 E2E 执行顺序

关键链路不并行，固定顺序如下。

### Gate A：干净隔离部署与只读基线

1. 使用独立 project/network/subnet/volumes/ports 创建 Phase 8 栈；首次整体创建可使用 Compose。
2. 后续所有业务服务 restart 只调用 `SERVICE_WATCHDOG_URL`。
3. 验证 Redis、MariaDB、service registry、Runner、API、Account、Orders、Market Data、Risk、Strategy、
   Strategy Spec、frontend 与 WebSocket。
4. 记录 active/selection/manifest/profile/gate，要求四者一致且 gate=false。
5. 读取两个 broker 的 open orders、positions 和连接状态；不产生交易副作用。

### Gate B：Sim→Alpaca

1. 起点强制为 Sim，且无运行策略、deployment、挂单、partial fill 或持仓。
2. 通过正式 activate API 发起 Sim→Alpaca，使用唯一 idempotency key。
3. 观察 WebSocket 全状态序列，不轮询 operation；REST 只用于终态 reconciliation。
4. 验证 selection、Runner identity、manifest、Account/Orders/Market Data 恢复和 gate=false。

### Gate C：能力拒绝

1. Alpaca active 时提交 MNQ future order request，必须在本地产生副作用前返回明确 capability error。
2. 启动 MNQ legacy strategy 与 Strategy Spec deployment，必须返回普通业务拒绝。
3. Alpaca、Orders DB 均不得新增 MNQ order；gate 不得残留。

### Gate D：取消与成交闭环

1. AAPL 1 股不可成交 DAY limit：提交、Orders DB 对账、取消、远端与本地 open orders 清零。
2. SPY 重复同一取消链路。
3. AAPL 1 股 market buy，等待 Filled、position=1、fill/PnL/metadata 对账；随后 market sell，等待 position=0。
4. SPY 重复同一 round-trip。
5. 每笔比较 client order ID、adapter UUID、status、quantity、fill price/time、commission、position effect、
   Orders DB、Runner executions 和 Alpaca dashboard；任一差异立即停止。

### Gate E：blocker 与 Alpaca→Sim

1. 若存在 TSLA 1 股，直接用它验证切换被 current positions blocker 阻断；否则临时保留 AAPL round-trip 的
   long=1 到 blocker 验证结束。
2. 验证 operation=`blocked`、selection 未变、无 restart、gate 释放。
3. 使用已批准的 Paper 平仓订单恢复所有测试标的 position=0。
4. 重新发起 Alpaca→Sim，不使用 override，要求 completed。

### Gate F：Sim→IBKR→Sim

1. 通过 target validate 确认 IB Gateway、2FA 和 core/package provider identity。
2. Sim→IBKR，验证 ready/manifest/dependent services/gate。
3. 不发送 IBKR 订单；按同一安全链路切回 Sim。
4. IB Gateway 的人工 2FA 不得通过日志或截图泄露账号信息。

### Gate G：故障注入与恢复

故障注入只在独立 Phase 8 stack/fake-watchdog 下执行，不破坏真实 Paper broker state：

1. target restart 返回失败：要求 selection 回 previous，终态 `failed_rolled_back`；
2. target ready/manifest mismatch：要求 rollback previous；
3. target 与 rollback 都失败：要求 `failed_manual_intervention`、gate 保持；
4. 使用正式 recover endpoint 执行 `rollback_previous`，验证 previous ready 后 gate 释放；
5. Redis unavailable、lock lease lost、dependent refresh failure 各产生确定终态；
6. 禁止直接清 Redis、改 selection 或跳过 verification。

### Gate H：完整交易日 soak

1. Alpaca active，从开盘前 15 分钟开始记录基线，覆盖 09:30–16:00 ET；
2. 持续订阅 AAPL/SPY realtime price、trade、quote、1m bar，记录断线、重连、队列和 lag；
3. 取消场景在 10:00–11:00 ET，round-trip 在 14:00–15:00 ET 各执行一次；
4. 收盘后执行 completed orders/executions/positions/account/Orders DB 最终 reconcile；
5. 所有测试订单和持仓必须归零后才可结束；最后切回 Sim。

## 6. 监控阈值与立即停止条件

| 指标 | 告警 | 立即停止 |
| --- | --- | --- |
| Runner ready | 单次 503 | 连续 60 秒非 ready |
| Trading/data WebSocket | 断开一次并自动恢复 | 5 分钟未恢复或重复 connection-limit |
| Redis/service registry | 任一 warning | DNS/auth/unavailable 持续 30 秒 |
| market data lag | >10 秒 | >60 秒或时间倒退/非 UTC |
| order acknowledgement | >10 秒 | 30 秒无确定结果；不得重发 unknown outcome |
| cancel completion | >30 秒 | 60 秒远端仍 open |
| fill/position reconcile | >30 秒 | 任一数量、方向、UUID、execution 去重差异 |
| gate | terminal 后仍 active 5 秒 | terminal 后 30 秒仍 active |
| service ERROR | 单条进入人工判定 | credential、重复订单、丢事件、未解释异常 |
| secret scan | 任一疑似命中 | 任何确认命中 |

出现立即停止条件后：停止发送新订单，先只读确认远端状态；可取消已知 open test orders；是否平仓必须在
本方案批准的最大数量范围内。`broker_order_outcome_unknown` 只能按 client order ID 查询，不得盲目重发。

## 7. 证据与脱敏

- 原始运行证据写入 `logs/phase8/<run-id>/`，目录不提交 Git；
- Git 中只保存脱敏的 `phase-8-verification-report.md`；
- 每个事件使用 UTC timestamp，同时附 ET 展示；
- 保存 operation ID、client order ID、adapter order UUID、HTTP/status code、数量与状态；
- account 只保存不可逆 fingerprint，不保存完整 ID；
- 不保存 credential value、hash、长度、前后缀、Compose 展开输出或 process env；
- 执行后用本次 secret 文件值对日志、报告、diff 做内存匹配扫描，命中必须为 0。

## 8. 文件级修改清单

获批后预计修改：

- 新增 `scripts/validation/phase8_broker_e2e.py`：带显式 `--paper-orders-approved` 与 run-id 的串行验收器；
- 新增 `tests/validation/test_phase8_broker_e2e.py`：默认只读、订单授权、数量上限、恢复和脱敏测试；
- 必要时修复验收发现的 core/adapters/Public 问题，但每项必须记录原因和独立回归；
- 更新 `docs/specification.md` 和 `docs/broker_runner/broker_runner_service.md`；
- 更新 `adapters/packages/alpaca-paper/README.md`、兼容矩阵与发布说明；
- 更新 Public README/README_en、安装升级和 credential rotation 文档；
- 新增 `phase-8-deployment-runbook.md` 与 `phase-8-verification-report.md`；
- 校验 OpenAPI 的 profiles、validate、activate、operation、recover 和 capability error schema；缺失才修改。

不得把 secret 或账户信息写入 fixture。不得为测试加入生产 fallback 或绕过 blocker 的隐藏开关。

## 9. 自动与人工测试清单

### 9.1 自动测试

- Broker SDK 与 adapters package 全量；
- Broker Runner/profile/asset capability 全量；
- switch store/orchestrator/Redis integration、Orders/Strategy/Strategy Spec gates；
- Account、Orders、Market Data focused/full suites；
- frontend broker runtime tests 与 `./scripts/run/frontend.sh check`；
- Public installer 8 组合矩阵、Compose config、wheel checksum/SBOM；
- Python compile、shell syntax、diff check、secret scan；
- E2E runner 的 dry-run/fake server tests。

### 9.2 人工验收

- desktop/mobile selector、键盘和 WebSocket terminal 状态；
- AAPL/SPY/TSLA Paper 操作逐步确认；
- Alpaca dashboard、Runner、Orders DB、Account positions 四方对账；
- IB Gateway 2FA 和 Sim→IBKR→Sim；
- 故障注入、manual intervention 恢复；
- 完整 NYSE 交易日 soak 与收盘后 reconcile；
- 最终 Runbook 按另一位操作人演练。

## 10. 回滚

### 10.1 交易状态

1. 停止发送新订单；
2. 只取消由本 run-id 创建且远端已确认存在的 open orders；
3. 在已批准数量上限内平掉 AAPL/SPY/TSLA 测试持仓；
4. 远端与 Orders DB 对账；unknown outcome 不重发；
5. 无挂单、无持仓后切回 Sim。

### 10.2 Adapter switch

- 正常失败只允许回 previous；
- rollback 失败保持 gate 和 `failed_manual_intervention`；
- 仅使用 `POST /runtime/broker-adapter-switches/{id}/recover` 的 `rollback_previous`；
- 不直接改 Redis，不手工清 gate，不启用 position override。

### 10.3 服务与版本

- 运行后 restart 全部走 watchdog；
- code/image rollback 恢复已记录的 core/adapters/Public commit 和镜像 digest；
- 不删除 volume；保留订单、audit、operation 和日志供调查；
- feature flags 回到默认 false，Public 默认是否开放由人工另行决定。

## 11. 灰度建议与独立决策

E2E 和 soak 全部通过后，建议先只对本地管理员/测试账户开启 UI 与 switch control plane，观察至少一个
额外交易日；不建议在 Phase 8 验收同一动作中直接改为所有 Public 安装默认开启。

以下必须分别决定：

1. 是否将 core switch/UI 默认值设为 true；
2. 是否让 Public 新安装默认启用 selector；
3. 是否激活 IBKR package provider；
4. 是否 push core/Public/adapters commits；
5. 是否发布 wheels、release tags 和 GHCR images。

## 12. 退出条件

- 自动测试、两组真实切换、Paper stock/ETF 闭环和 futures 双层拒绝全部通过；
- 故障注入与 `failed_manual_intervention` 恢复完成；
- 完整 NYSE 交易日 soak 没有未解释订单、持仓、fill 或事件差异；
- 最终所有测试 open orders 和 positions 为 0，active adapter 回到 Sim，gate=false；
- Runbook 完成独立演练，文档与 OpenAPI 收口；
- 人工签署 E2E 验收；
- feature flag 默认值单独决策。

## 13. 请求批准文本

建议人工批准时明确回复：

> 验收 Phase 7，通过；批准 Phase 8 最终实施方案。允许创建独立 Phase 8 验证栈、执行自动测试与故障
> 注入、执行 Sim→Alpaca→Sim 和 Sim→IBKR→Sim；批准在 Alpaca Paper 账户于 NYSE 常规交易时段
> 对 AAPL、SPY 各最多 1 股执行 limit 提交/取消和 market round-trip，并在确认现有 TSLA long=1 时
> 最多卖出 1 股用于清理；批准一个完整交易日 soak。禁止 Live、IBKR 订单、position override、直接 Redis
> 修改、远程 push、package/release、GHCR 发布和默认开启 feature flag；这些仍需分别批准。
