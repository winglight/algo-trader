# Phase 5 受控 Broker Adapter 切换验证报告

> 状态：`CONTROL_PLANE_ENABLED_FIRST_SWITCH_BLOCKED_SAFELY`
> 日期：2026-07-16
> 未执行：selection 切换、真实订单、生产 provider 激活、远程 push、package/release

## 1. 实现范围

- Redis lock/renewal/owner-safe unlock；
- persistent gate、operation、7 天 idempotency；
- active selection CAS；
- 明确终态与 previous-only rollback；
- target read-only profile validation；
- current/target 双端 open orders、partial fill、positions preflight；
- Orders、Legacy Strategy、Strategy Spec 后端 gate；
- watchdog-only Runner/dependent restart；
- ready/manifest verify、rollback、manual intervention、recover；
- API startup non-terminal recovery；
- WebSocket transition/adapter changed 投影和 audit reporter；
- feature flag 默认关闭。

未修改订单 schema、adapter protocol、adapters vendor 交易实现、Public 安装器或前端 UI。

## 2. 安全结论

- gate 在 preflight 前创建；
- Redis 不可用时 switch 和已启用业务 gate 均 fail closed；
- selection 只有 CAS writer；
- target 失败不会自动选择 Sim；
- rollback 失败保留 gate；
- cancel/reconcile/stop 路径未被 gate 阻断；
- profile probe 不设置 trade/position/account handler，不提交订单，并在 finally 关闭临时 adapter；
- WebSocket/audit payload 不包含 credential、account ID 或 Docker metadata。

## 3. 自动与隔离集成证据

| 范围 | 结果 |
| --- | --- |
| Redis store + state machine + API/service gate focused | 17 passed |
| 独立 `127.0.0.1:6399` Redis + fake-watchdog | 8 passed |
| Broker Runner + Orders 全量 | 235 passed |
| Strategy start + Strategy Spec start targeted | 3 passed |
| Python compile / diff check | PASS |

隔离 Redis 使用唯一 key prefix、关闭 RDB/AOF，测试后删除 key 并停止进程。未连接项目 Redis，未读取或写入当前 active selection。

Strategy Spec 大型 runtime 测试文件全量执行存在 28 个与 Phase 5 start gate 无关的既有 workflow monkeypatch/runtime subscription 失败；本报告未将其计入 PASS，也未修改这些失败。Phase 5 涉及的 `start_deployment` 定向回归通过。

## 4. 状态机注入结果

| 场景 | 结果 |
| --- | --- |
| 正常 previous→target | `completed`，selection=target，gate 释放 |
| current position blocker | `blocked`，selection 不变，无 restart |
| target verify failure | CAS 回 previous，`failed_rolled_back` |
| rollback verify failure | `failed_manual_intervention`，gate 保留 |
| Redis unavailable | 稳定 unavailable code，无内存 fallback |
| duplicate idempotency key | 同 target 返回原 operation，不同 target conflict |

## 5. 默认关闭部署结果

2026-07-16 已通过 service-watchdog 依次重启 `broker-runner`、`orders`、`strategy`、`strategy-spec` 和 `api`，仅加载代码：

- 部署前 active profile：`alpaca_paper`；
- 部署后 active profile：`alpaca_paper`，selection 未变化；
- Runner `readyz` 为 ready，connection adapter 为 `alpaca_paper`；
- Orders、Strategy、Strategy Spec、主 API health 均通过；
- `GET /runtime/broker-adapters` 返回 404，证明控制面 feature flag 仍关闭；
- 部署后五项服务日志未发现本次启动产生的新 ERROR；
- 没有调用 profile validate、activate、recover，没有执行 credential probe 或真实 switch。

`.env.example` 和三项业务服务 env example 均保持 switch/gate flag 为 `false`。本阶段未执行真实 adapter switch，符合审批边界。

## 6. 首次真实切换演练

2026-07-16 获得单独批准后，在本地 `.env` 启用 switch 与 gate，并通过
service-watchdog 重启 Orders、Strategy、Strategy Spec 和主 API。目标为
`ibkr_paper`，只读 target validation 通过。

首次 operation `bsw_827b2321a8b94eb999c862586c392662` 暴露并安全阻断了两个实现问题：

- current broker positions 使用了错误路由；
- 首次控制面操作时，缺失的 Redis selection 没有从 Runner active profile 初始化。

修复后新增首次 selection 初始化测试，Broker Switch store/orchestrator 定向测试为
`9 passed`，API 通过 watchdog 重启加载修复。第二次 operation
`bsw_cb43378231db4805b38bdcc926a03712` 以 `blocked` 终止，唯一业务原因是：

- current broker：TSLA 非零持仓 1 股；
- Account：同一 TSLA 非零持仓 1 股。

最终 active profile 和 Runner identity 均为 `alpaca_paper`，gate 已释放，未重启
Broker Runner、未修改为 `ibkr_paper`、未撤单或自动平仓。控制面和业务 gate 保持启用，
等待人工处理持仓后使用新 idempotency key 重新发起切换。
