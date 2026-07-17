# Phase 8 端到端验收与灰度启用验证报告

> 日期：2026-07-17 至待完成
>
> 状态：`IN_PROGRESS`
>
> 审批引用：`phase8-approved-20260717`

## 1. 当前结论

Phase 7 已由人工验收通过，Phase 8 最终方案及真实切换、Alpaca Paper 订单、故障注入和完整交易日
soak 范围已批准。Phase 8 正在执行；在完成收盘后归零、全量对账和 secret scan 前不得标记 PASS。

## 2. 已完成实现

- 新增 fail-closed 单步验收驱动 `scripts/validation/phase8_broker_e2e.py`；
- credential 只允许 `0400/0600` 单行普通文件，API 只允许 loopback；
- mutating command 要求审批 flag 和非空审批引用；
- AAPL/SPY/TSLA、方向和 1 股上限固定，TSLA 只允许确认 long=1 后卖出；
- limit price 必须为最新价格 50% 以下的正值；
- cancel 只允许同一 run-id 产生的 order ID；
- evidence 使用 `0700/0600`，secret 脱敏、account fingerprint；
- 修复 Public installer 未持久化 network/port/container override，避免后续重建漂移到默认栈；
- Public 应用和 watchdog allowlist 支持独立 container prefix，IB Gateway 名称可隔离。
- 修复 Sim 期货跨夜 session 使用本地 calendar date 去重导致指定历史窗口为空；
- 修复 Market Data cooldown 恢复持有 Broker Runner restart lock 时递归进入有序恢复造成的自死锁；
- 补齐 broker runtime control-plane OpenAPI summary 和响应 schema；
- 修复 adapter 切换时跨账户比较资金量导致的全局风控误暂停：Broker Runner 在 HTTP/推送账户摘要中透传唯一 adapter 身份，Risk 的资金基线、回撤和暂停状态按 adapter/account fingerprint 隔离，Orders 只读取当前 adapter 的作用域并在作用域缺失时 fail-closed。
- 修复 Public installer 的 middleware 隔离持久化：`middle/.env` 与根 `.env` 使用相同 project、network、subnet、IP prefix 和 IB Gateway 容器名；watchdog 从最终候选配置读取 IB 容器名；最终访问 URL 从持久化 frontend port 计算，不再回落到 5173。

## 3. 独立栈基线

验证栈使用独立 project、network、subnet、container prefix、volumes、frontend 端口和 watchdog 端口。
所有 13 个容器位于同一 network。Public installer 的隔离参数已持久化到运行目录 env，后续 recreate
不会回落到默认 `stack` 或默认容器名。

当前 Alpaca Paper Runner `/healthz` 与 `/readyz` 均为 HTTP 200，连接状态为 ready。主 API 的 runtime、
positions、open orders 和 system/service discovery 连续三次只读基线成功；active=`alpaca_paper`、
gate=false、核心依赖服务均 online。只读确认 Alpaca Paper 存在测试前既存 TSLA long=1，AAPL/SPY
为零，open orders 为零。自本验证栈启动窗口起的容器日志未发现 ERROR/WARNING；历史共享日志不计入本栈。
账户信息只保存在脱敏 evidence 中。

## 4. 自动测试

| 范围 | 结果 |
| --- | --- |
| Phase 8 driver unit tests | PASS，14 passed |
| Public installer 组合矩阵与 Nginx | PASS，31 installer + 4 Nginx = 35 passed；包含 middleware 二次安装持久化专项回归 |
| switch/orchestrator/Redis/gates | PASS，23 passed、1 environment skip |
| Broker Runner | PASS，76 passed |
| adapters packages | PASS，52 passed、1 optional SDK source-test skip；派生镜像真实 import 已验证 |
| Orders / Account / Market Data | PASS，160 / 24 / 183 passed |
| OpenAPI contract | PASS，10 项 focused suite passed |
| frontend selector / check | PASS，专项测试、lint、production build 均通过 |
| adapter/account scoped global risk | PASS，Risk + Orders + Broker Runner 完整组合回归 413 passed；专项回归 61 passed |
| compile / shell / diff | PASS |
| 最终 secret scan | 待真实 E2E/soak 后执行 |

交易日前已使用本次 8 个 secret file 的完整值对 Git diff、Phase 8 文档/驱动/测试和 evidence 执行内存
匹配扫描：40 个 blob，命中 0。收盘后仍需对新增 evidence 和最终 diff 重跑同一检查。

## 5. 真实验收进度

| Gate | 状态 | 说明 |
| --- | --- | --- |
| A 独立部署与基线 | PASS | network 漂移已修复；连续三次基线与启动窗口日志审计通过 |
| B Sim→Alpaca | 待执行 | 先按审批清理既存 TSLA，随后从零状态执行正式切换 |
| C MNQ 能力拒绝 | PASS | Alpaca active 时 MNQ FUT 请求以 HTTP 400 `Active broker adapter does not support asset class FUT` 拒绝；拒绝后 position 不变、open orders=0、gate=false |
| D AAPL/SPY 闭环 | 待市场窗口 | 每标的最多 1 股 |
| E blocker 与 Alpaca→Sim | PASS（blocker） | operation `bsw_018047b72d044c98bbf79a4c9171ecc0` 在无 override 情况下因 current-broker/account 均检测到 1 个非零持仓进入 `blocked`；active 保持 Alpaca、gate 自动清除、open orders=0 |
| F Sim→IBKR→Sim | USER_WAIVED | 2026-07-17 用户明确取消 IB 测试：同一 IB 账户已在其他地点运行，本栈无法建立并发 Gateway 会话；profile 安装、selector 配置、独立容器/network/watchdog 映射已验证，不宣称连接或切换 PASS，不发送 IBKR 订单。本栈 Gateway 已通过 watchdog 停止。 |
| G 故障注入与恢复 | PASS（自动隔离） | target restart/verify、dependent refresh、lease lost、store unavailable、rollback failure、manual recover 均为确定终态 |
| H 完整交易日 soak | 待交易日结束 | 09:15–16:00 ET 加收盘后对账 |

## 6. 尚未执行与边界

截至本记录，Phase 8 尚未发送新 Paper 订单，尚未执行正式 adapter switch 或 recovery。IBKR 真实连接与切换已按用户指示从本次验收中豁免。没有修改 Redis
selection/gate，没有启用 position override，没有 Live/IBKR 订单，没有 push、release、GHCR 发布或默认
开启 feature flag。

最终报告必须补齐 operation/order/execution 的脱敏对账、故障注入终态、soak 指标、最终零持仓/零挂单、
active=Sim、gate=false 和 secret scan 结果。
