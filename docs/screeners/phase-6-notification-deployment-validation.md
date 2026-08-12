# Phase 6 — Notification 与 Deployment 验证

> 本文是当时实现的历史验证记录，不再定义当前自动交易架构。手动选择已知 Symbol 创建普通 Deployment 继续保留；文中的 `AUTO_PAPER` 按事件创建普通 Deployment 已被废弃。替代方案目前仅完成设计，参见 [SCREENER_ONE_SHOT Deployment](./screener-one-shot-deployment-design.md)。

状态：**COMPLETED / AUTOMATED + DATABASE + DRAFT DEPLOYMENT VERIFIED**
更新时间：2026-08-11

## 1. 已实现范围

- Notification Settings 新增 `screeners` module，browser 默认开启、Telegram 默认关闭；
- `screeners.notification.request/result` Redis contract 与独立 API notification bridge；
- browser 通知复用现有 NotificationManager 与 WebSocket hub，不新增轮询；
- Telegram 复用现有 dispatcher，Screeners 不读取或返回 token/chat ID；
- channel 状态区分 `SENT/BLOCKED/UNAVAILABLE/FAILED`，并持久化 result/error；
- Redis `SET NX` 七天 idempotency key 防止 action recovery 后重复通知；失败、关闭或
  未配置渠道会释放 key，允许显式 retry；
- `screeners_actions` durable action ledger、唯一 idempotency key、进程恢复与显式 retry；
- Event APIs：读取 action trace、重试通知、手动创建 deployment；
- Runtime 在 HOD event 落库后调度 actions，并记录 ACT stage；action 失败不会终止 scanner；
- `POST /internal/spec/deployments/from-screener-event`；
- package/version/template/runtime profile/symbol/event/revision/actor 均使用精确 identity；
- internal route 强制 `paperOnly=true`、`Idempotency-Key`、published package/version、
  broker capability、active duplicate、最大并发与 symbol cooldown；
- deployment 只创建 `draft`，不调用 start，不产生即时订单；
- source/event/actor/mode/template/idempotency 写入 deployment runtime override，并记录
  `strategy_spec.deployment.created_from_screener` audit event；
- 自动模式只允许 `AUTO_PAPER`，Definition 缺少精确 target 时在 compile 前拒绝；
- shared broker capability 将旧 symbol inference 的 `CRYPTO` 规范化为明确的
  `CRYPTO_SPOT`，不把 `CRYPTO_PERPETUAL` 合并进现货能力。

## 2. API 与状态闭环

```text
HOD event persisted
  -> screeners_actions PENDING/RUNNING
  -> notification request -> existing dispatcher/WebSocket -> result trace
  -> manual or AUTO_PAPER Strategy Spec request
  -> capability/risk/duplicate gates
  -> one draft deployment, started=false
```

新增接口：

```http
GET  /screeners/events/{eventId}/actions
POST /screeners/events/{eventId}/notifications/retry
POST /screeners/events/{eventId}/deployments
POST /internal/spec/deployments/from-screener-event
```

## 3. 验证结果

| 范围 | 结果 |
|---|---:|
| Phase 6 affected Python 3.11 regression | 74 passed, 4 integration skipped by default |
| Screeners complete suite | 56 passed, 3 integration skipped by default |
| Phase 6 real MariaDB action integration | 1 passed |
| Strategy Spec live HTTP draft deployment integration | 1 passed |
| `ati-shared-sdk` full suite | 343 passed |
| Ruff（Phase 6 changed files + SDK change） | passed |
| Python compile + `git diff --check` | passed |

真实 MariaDB integration 验证：

- event 到 definition/run revision 的关联；
- 同一个 `eventId:channel` 两次 ensure 只保留一条 action；
- `PENDING -> RUNNING -> SENT` compare-and-set；
- notification result JSON 可查询；
- 测试数据在 `finally` 中按唯一前缀删除。

真实 Strategy Spec HTTP integration 验证：

- 临时 published package/version 通过现有 `/spec/packages/from-spec` 创建；
- internal route 创建一个 `draft` deployment，`started=false`、`startedAt=null`；
- 相同 event 与 idempotency key 重试返回相同 deployment，`deduplicated=true`；
- 测试通过现有 package delete API 精确删除临时 package 及其 draft deployment。

## 4. 能力门槛验证

首次实机请求使用 `AAPL/STK` 时，当前主 Broker Runner 是 OKX Demo Paper，因此
Strategy Spec 正确返回 `Active broker adapter does not support asset class STK`。没有为
通过测试而放宽 capability guard。

随后使用当前 Paper adapter 支持的 spot symbol 验证通用 draft/idempotency 数据面。
IB Paper + STK 的成功路径由注入 `PAPER` manifest 的服务测试覆盖；LIVE manifest、未发布
package/version、active duplicate、并发上限与 cooldown 都在服务端 fail closed。Screeners
V1 runtime 仍只支持 IB，当前 adapter 不匹配时不能启动或转换 Definition。

## 5. Exit Gate 结论

- 一个 event 每个通知渠道只有一个 durable action 和一个 idempotency identity；
- browser/Telegram 的关闭、未配置、失败与成功均可从 action trace 区分；
- 手动与 AUTO_PAPER 共用同一 Strategy Spec internal contract；
- 同一 event 重试不会创建第二个 deployment；
- 创建 deployment 不等于启动策略，不会立即下单；
- LIVE、能力不匹配和不完整 target 均不能绕过后端门禁。
