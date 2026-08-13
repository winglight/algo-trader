# Phase 4 — Capability、Catalog、Compiler、Preset 与 Preview 验证

状态：**IMPLEMENTED / AUTOMATED + DATABASE VERIFIED / LIVE EXIT GATE BLOCKED**
更新时间：2026-08-11

> 历史说明：本报告记录 Phase 4 当时的双 Scan 交集验证证据。当前
> `screener.definition.v1` 已收紧为单个 Primary Scan Code；原生 Scanner Field
> 作为 `filter_options` 与 Scan Code 一次提交，custom condition 在返回后由
> Screeners 后端执行。当前契约与验收以 `detailed_design.md` 为准。

Phase 4 当前不提交。原因不是自动化或数据库失败，而是完整 IB Fields Preview 必须取得
实时数值行情；Phase 2 的严格只读复验仍收到 IB 原生 `10197`。

## 1. 已实现范围

### 统一 Capability

- Broker manifest 投影为单一 `screener.capability-profile.v1`；
- profile 只返回稳定 code/i18n key/value，不返回 HTML；
- V1 只有 IB 可启动，其他 Adapter 可见但返回明确 blocker；
- future REST Adapter 可编译成 `DISCOVERY_REST_REFRESH + INTERVAL`，V1 Start
  必须拒绝；
- active Catalog version 只投影给相同 provider，禁止 CCXT 等 Adapter 误显示 IB
  Catalog；
- profile 变化以内容 hash 保存 capability snapshot。

### IB Catalog

- 每日 IANA timezone scheduler；
- Redis 单 owner 锁、owner-safe 续租/释放；
- 只通过 Broker Runner `/broker/scanner/parameters` 取得 XML；
- 4 MiB 上限、DTD/ENTITY/错误 root/重复 key/空目录拒绝；
- Scan Code 归一为 `discovery_source`，Field 归一为 `native_field`；
- key/name/description/type/operators/enum/compatibility 与 3 字符 search；
- source hash 不变只更新 `lastCheckedAt`，不生成重复版本；
- 数量异常下降不激活；
- 三次重试、同步 run 历史、last-known-good 保留、48 小时 stale gate；
- 管理员 refresh idempotency contract；
- override key 不可变、disable tombstone、unverified Start blocker。

真实 IB Catalog 刷新结果：

```text
sourceSha256=567b745cdfdbfb04236f994ca5d9bf1aa31a0eac5f277a9e974c4d527fd123bf
version=ib:567b745cdfdbfb04236f994c
normalizedItems=1441
secondRefresh.changed=false
```

`TOP` discovery search 能找到 `TOP_PERC_GAIN`；2 字符查询返回 422。完整 XML
原文不进入前端响应。

### Definition、Compiler 与 V1 Preset

- 统一 9-step Logical Definition；
- adapter binding 创建后不可变；
- immutable revision + `If-Match` CAS；
- Discovery 只支持 `ALL` 交集，Filters 只支持 `ALL`；
- Catalog version/item、跨 Adapter、stale/unavailable/unverified override 校验；
- native discovery、market、history、news 与 future interval task 编译；
- Custom Fields 使用共享 Formula Feature Engine，包含 dependency/cycle/type/lookback；
- V1 `Small Cap - High of Day Momentum` preset：
  `TOP_PERC_GAIN ∩ HOT_BY_VOLUME`、price range、floatSharesBelow、RVOL、News、
  NEW_HOD、04:00–16:00 ET；参数均可修改。

### Preview

- `POST /screeners/definitions/{id}/previews` 返回 202；
- persisted QUEUED/RUNNING/COMPLETED/FAILED/CANCELLING/CANCELLED lifecycle；
- `throughStage` 支持 Discovery、Fields、Custom Fields、Filters；
- 每阶段 input/output count、Top 10 与 duration；
- 每 symbol 保存 input/output/status/reason/error；
- details offset/limit 分页；
- Redis progress/result event；
- Preview 永远 `actionsDisabled=true`，不会通知或创建 Deployment；
- 进程重启把未完成 Preview 标记失败；
- 详细 stage/symbol trace 按 7 天 retention 清理。

## 2. 验证结果

| 范围 | 结果 |
|---|---:|
| Screeners unit/contract tests | 37 passed, 1 integration skipped by default |
| Phase 4 real MariaDB integration | 1 passed |
| `ati-shared-sdk` full suite | 340 passed |
| Ruff（Screeners 全目录） | passed |
| Screeners readiness（DB/Redis/Registry/Runner/Strategy Spec） | ready |
| OpenAPI Phase 4 routes | present |

真实 MariaDB integration 使用唯一 test ID，并在 `finally` 中按 test-only prefix 删除
Preview run、stage、symbol trace、Definition/revision 和 Catalog override；验证后无测试数据残留。

自动化 Preview 使用两个完整 replace snapshot 验证：

```text
TOP_PERC_GAIN rows ∩ HOT_BY_VOLUME rows = 1 candidate
price=10
relative_volume=5
has_news=true
final filter output=1
actionsDisabled=true
```

## 3. 未完成的 Live Exit Gate

Phase 4 Exit Gate 仍要求管理员在 IB Paper 完成：

```text
Discovery -> Fields -> Custom Fields -> Filters
```

当前隔离 Runner 已连接 IB Paper，Scanner 与 Catalog 可用；但 realtime price 被 IB
原生 `10197 No market data during competing live session` 拒绝。当前账户还曾对
`floatSharesBelow` 返回 `10360`，该限制会以稳定 code 和逐 symbol/stage error 显示，
不会静默移除条件或使用 proxy。

只有实时行情占用释放、所选条件在当前 IB profile 可用，并完成真实四阶段 Preview
后，才把 Phase 4 标为 COMPLETED 并提交。
