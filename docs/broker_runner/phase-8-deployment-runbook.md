# Phase 8 端到端验收与灰度启用 Runbook

## 1. 范围与硬边界

本 Runbook 只适用于已批准的独立 Public Phase 8 验证栈。允许 Sim、Alpaca Paper、IBKR Paper
真实切换，AAPL/SPY 各 1 股 Paper 测试，确认既存 TSLA long=1 时卖出 1 股，以及隔离故障注入和
完整 NYSE 常规交易日 soak。

本次 2026-07-17 执行中，用户因同一 IB 账户已在其他地点运行而明确取消 IBKR 连接与切换测试。
因此第 5 节步骤 6 不执行，报告标记 `USER_WAIVED` 而非 PASS；本地 IB Gateway 必须通过 watchdog
保持停止，禁止为完成验收而抢占或中断外部会话。

禁止 Live、IBKR 下单、position override、直接修改 Redis、默认开启 feature flag、push、release
和镜像发布。运行中的服务重启必须使用 watchdog HTTP action，不能从业务服务或人工直接调用 Docker。

## 2. 操作凭据与证据

- credential 只放在权限为 `0400` 或 `0600` 的单行普通文件中；
- Phase 8 驱动只连接 loopback HTTP，拒绝命令行明文密码；
- 每次运行使用唯一 `run-id`，证据写入 `logs/phase8/<run-id>/evidence.jsonl`；
- 证据目录权限为 `0700`、文件为 `0600`，账户只记录不可逆 fingerprint；
- 不运行会展开 credential 的 `docker compose config`，不把 env、secret hash、长度或片段写入报告。

本次审批引用统一使用 `phase8-approved-20260717`。

## 3. 交易日前基线

1. 确认所有容器都在同一个独立 network，容器名、project、volume、前端和 watchdog 端口不与现有栈冲突。
2. 连续三次验证 Runner `/healthz`、`/readyz`、主 API runtime、positions 和 open orders。
3. 核对 Redis service registry、active selection、profile、manifest、gate，且没有 DNS/auth/connection-limit 错误。
4. 从 Alpaca clock 与官方 NYSE 日历确认常规交易日和当前市场状态；市场关闭时不得发送 market order。
5. 只读确认 AAPL、SPY position=0；TSLA 只有在 long=1 时才允许执行已批准的清理卖出。
6. 每次 adapter 切换完成后，先确认账户摘要存在唯一 `BrokerAdapterId`，并等待 Risk 建立该 adapter/account 的独立作用域；此时 Orders 才可放行非减仓订单。不得把上一 adapter 的 initial/peak equity、drawdown 或 halt 用于当前账户。

只读基线命令：

```bash
python scripts/validation/phase8_broker_e2e.py \
  --base-url http://127.0.0.1:25173 \
  --admin-password-file /secure/phase8/admin-password \
  --run-id <run-id> baseline
```

## 4. 单步执行原则

驱动是显式单步工具，不自动等待、不轮询 switch operation、不重试 unknown order outcome。全局审批参数必须
放在子命令前：

```text
--approval-reference phase8-approved-20260717
--paper-orders-approved
--switches-approved
```

每一步之后通过 WebSocket 观察推送终态，再运行一次只读 reconciliation。只有当前步骤无差异、gate=false
且没有 open test order、当前 adapter 的风险作用域已建立才可继续。任何 HTTP timeout 或 `broker_order_outcome_unknown` 都按 client order ID
查询，禁止重发。

## 5. 切换与能力拒绝

起点必须是 Sim，且 current/target 均无 position、open/partial order 或运行策略。顺序固定为：

1. validate `alpaca_paper`；
2. activate `alpaca_paper`，记录 operation ID；
3. 通过 WebSocket 观察状态，终态后用 `operation --expect completed` 对账；
4. 验证 MNQ future order 被 400/409/422 capability error 拒绝，远端和 Orders DB 无新增；
5. Alpaca 测试归零后切回 Sim；
6. validate/activate `ibkr_paper`，只验证连接、manifest、服务刷新和 gate；
7. 不发送 IBKR 订单，切回 Sim。

真实切换不允许 `allow_current_positions`，不允许 direct selection write。

## 6. Alpaca Paper 订单

只在 10:00–15:30 ET 发送成交订单。AAPL/SPY limit-cancel 使用最新只读价的 50% 以下正价格；固定
DAY、BUY、1 股。提交后确认本地/远端 Submitted，再只取消同一 run-id 创建的 order ID。

market round-trip 固定顺序：AAPL BUY 1→确认 Filled/position=1→SELL 1→position=0；SPY 重复。
TSLA 仅在实际 position 恰好为 long=1 时执行 SELL 1。每笔必须核对 client order ID、adapter UUID、
status、fill、execution 去重、Orders DB 和 position。

## 7. 故障注入

故障注入只使用 fake watchdog/隔离测试，不改变真实 Paper 状态。覆盖 target restart failure、manifest
mismatch、rollback failure、Redis unavailable、lease lost 和 dependent refresh failure。双重失败必须进入
`failed_manual_intervention` 并保持 gate；恢复只调用正式 recover endpoint 的 `rollback_previous`。

## 8. 完整交易日 soak

从 09:15 ET 记录 pre-open 基线，覆盖 09:30–16:00 ET，收盘后完成最终对账。订阅 AAPL/SPY price、
trade、quote、1m bar；记录断线、重连、lag、队列和重复事件。10:00–11:00 ET 执行取消场景，
14:00–15:00 ET 执行 round-trip。期间不使用前端轮询。

停止阈值以实施方案第 6 节为准。停止后不发送新订单，只读确认远端状态；只能取消本 run-id open order，
只能在已批准数量内平掉测试持仓。

## 9. 收尾与退出

收盘后要求 AAPL/SPY/TSLA position=0、test open orders=0、Orders DB 与远端无差异、active=Sim、
gate=false。执行 secret value 内存匹配扫描，命中必须为 0。将脱敏结论写入
`phase-8-verification-report.md`；不提交 `logs/phase8` 原始证据。
