# Screeners Phase 0 基线审查与验证结果

状态：**COMPLETED**
完成时间：2026-08-11
范围：旧 Strategy Screener 删除、共享契约冻结、IB Paper 外部事实验证

## 1. 阶段结论

Phase 0 Exit Gate 已满足。

旧 Screener 已按要求直接删除，不保留迁移、冻结或兼容边界。仓库中仍使用的 `scanner` 只表示 Broker Adapter/Market Data 的底层原生能力，不是旧 Screener 产品。

IB Paper 验证通过隔离、只读 Runner 完成：正式 Runner 的 active adapter 始终保持 `ccxt_crypto`，验证 Runner 使用独立 client ID、无 Redis、无服务注册，完成后已停止并删除。所有 fixture 均脱敏，不含账户、凭据、host secret、完整 vendor XML、新闻标题或正文。

当前 IB profile 有两项已知运行限制，但它们不再是“未决事实”：

- Float 原生 filter `floatSharesBelow` 对当前账户返回 IB `10360 not allowed`；Capability 必须阻断依赖该条件的 Start；
- 实时行情 snapshot 因 competing live session 返回 IB `10197`；Capability/preflight 必须阻断实时运行，不能回退到另一 Adapter。

这些限制是 Phase 2 需要稳定映射的 capability/error，不影响 Phase 0 契约冻结完成。

## 2. 旧实现直接删除

### 2.1 后端

- 删除旧 `src/strategy/screener_service.py`、`screener_repository.py`、`screener_ai.py`；
- 删除旧 `src/strategies/screener.py`；
- 删除 Strategy service、Gateway、registry、repository、runner、metrics、orders、playback、schedule、watchlist、audit 中的 Screener 特殊分支；
- 删除旧 Strategy Screener metadata/run/results/AI API；
- 删除旧 `screener_profile`、`screener_schedule` DTO、配置和数据库表/索引；
- 删除 scanner metadata fallback 及 Docker copy；
- 删除旧调试脚本和专属测试。

### 2.2 前端

- 删除 `ScreenerDetailContainer`、`ScreenerDetailPanel`、`ScreenerResultsPanel` 及样式；
- 删除 `screenerAiApi.ts`；
- 删除 Strategy Editor 中旧 Screener template、表单、metadata、AI、schedule 和 preview；
- 删除 Strategy list/detail/performance/dashboard/positions/store/thunk/type/realtime/watchlist 中旧 Screener 特殊分支；
- 删除旧 Screener i18n。

Broker Adapter capability 页面中的 `scanner` 文案保留，因为它描述的是底层 Adapter capability。

## 3. 契约冻结结果

契约样例位于 `tests/screeners/fixtures/`，由无第三方依赖的 `tests/screeners/verify_phase0_contracts.py` 验证。

已冻结：

- `screener.definition.v1`；
- `adapterBinding` 创建后不可变；
- binding 更新返回 `409 screener_adapter_binding_immutable`；
- 跨 Adapter field/source 引用返回 `422 screener_cross_adapter_reference`；
- `screener.capability-profile.v1`；
- normalized Physical Task；
- `screener.event-envelope.v1` Redis envelope；
- `screener_` 错误码 namespace；
- Discovery 和 Filter 仅支持 `ALL`；
- synthetic REST profile 使用相同公共结构，但 `v1StartAllowed=false`，V1 不实现或访问 Alpaca。

## 4. IB Scanner Catalog 实测

### 4.1 原始 Catalog 摘要

| 项目 | 实测值 |
|---|---:|
| Root | `ScanParameterResponse` |
| 原始 XML bytes | 1,800,730 |
| SHA-256 | `567b745cdfdbfb04236f994ca5d9bf1aa31a0eac5f277a9e974c4d527fd123bf` |
| ScanType | 495 |
| AbstractField | 1,364 |
| Column | 1,846 |

仓库只保存必要节点的脱敏 subset，不保存完整 vendor XML。

### 4.2 V1 Scan Code

| key | name | instruments | access | 实际 API rows |
|---|---|---|---|---:|
| `TOP_PERC_GAIN` | Top % Gainers | 包含 STK/US equity | allowed | 50 |
| `HOT_BY_VOLUME` | Hot Contracts by Volume | 包含 STK/US equity | allowed | 50 |

两者在 `STK.US.MAJOR`、`priceAbove=2`、`priceBelow=20` 下均实测返回 50 行标准化结果，包含 rank、symbol、conId、exchange、currency、secType。

### 4.3 V1 Native Filter

| key | name | 类型/语义 | 实测 |
|---|---|---|---|
| `priceAbove` | Price Above | number/min | allowed |
| `priceBelow` | Price Below | number/max | allowed |
| `floatSharesBelow` | Float Shares Below | number/max，vendor `REUTFUND` | IB `10360 not allowed` |

Float 不使用 market-cap proxy。V1 的精确来源是 IB native scanner predicate；Scanner row 不返回 Float 数值，因此该能力是 `FILTER_ONLY_PREDICATE`。当前账户权限不足时 Start 必须失败，不能把 PENDING 当 FAIL，也不能静默移除条件。

Fundamental report fallback 同样实测返回 IB `10358 Fundamentals data is not allowed`，所以不能作为当前 profile 的替代数据源。

## 5. Scanner 生命周期、限制与错误

### 5.1 Snapshot 语义

- `reqScannerSubscription` 的 `updateEvent` 在 12 秒观察窗内产生一份 10 行完整列表；
- 每份列表 rank 为 0–9，按完整 replace snapshot 处理；
- native update 不带 sequence，Runner 必须分配 monotonic sequence；
- cancel 后 IB 返回 `162 API scanner subscription cancelled`，这是正常关闭，不是运行失败；
- 当前一次性 Runner API 等待固定时间后读列表并 cancel，没有持续 stream/owner/heartbeat/sequence。

### 5.2 实测限制

| 限制 | 实测 |
|---|---|
| 同时 Scanner subscriptions | 10 |
| 第 11 个 subscription | IB `322 Only 10 simultaneous API scanner subscriptions are allowed` |
| 请求 rows=100 | 仅返回 50，rank 0–49 |
| V1 API rows capability | 50 |

Catalog 内 ScanType 的 `snapshotSizeLimit=500` 不是当前 API 实际返回上限，前端不得使用该值代替 normalized capability 的 50。

### 5.3 原生错误映射基线

| IB code/context | V1 stable code/处理 |
|---|---|
| `322` concurrency | `screener_scanner_subscription_limit` |
| `162` disabled scan | `screener_scanner_code_disabled` |
| `162` explicit cancel | 正常 stream close |
| `365` after rejected/cancelled subscription | secondary error，抑制 |
| `10197` competing live session | `screener_market_data_competing_session` |
| `10358` Fundamentals denied | `screener_fundamental_permission_denied` |
| `10360` Scanner filter denied | `screener_scanner_filter_not_allowed` |

当前 Runner 对无效 scan code 错误地返回 `200 []`，没有投影 IB `162`；这是 Phase 2 的明确修复项。

## 6. Market Data 与 Session 语义

对同一 US stock、`2 D / 5 mins / TRADES` 实测：

| mode | bars | 首个 UTC | 最后 UTC | volume sum |
|---|---:|---|---|---:|
| `useRth=true` | 156 | 13:30 | 19:55 | 10,977,141 |
| `useRth=false` | 382 | 08:10 | 23:55 | 30,068,574 |

因此 V1 语义冻结为：

- `previous_rth_close` 取前一 RTH session 最后有效 close；
- `session_volume`、HOD、RVOL 必须携带明确 `sessionMode=RTH|EXTENDED`；
- RTH 和 Extended history/cache key 不得混用；
- `useRth=false` 覆盖盘前与盘后，但仍由 exchange calendar/session context 切分交易日；
- realtime snapshot 当前返回 IB `10197`，preflight 必须显示 competing session 限制。

## 7. News 与 Float

### 7.1 News

当前 profile 返回 8 个 provider：`BRFG`、`BRFUPDN`、`DJ-N`、`DJ-RTA`、`DJ-RTE`、`DJ-RTG`、`DJ-RTPRO`、`DJNL`。

对一个候选 symbol 的 7-day Historical News metadata 查询实测返回 8 条，未读取或保存标题/正文。V1 `has_news` 来源冻结为：

```text
Broker Runner Historical News query
-> bound adapter provider list
-> query on symbol enter
-> any metadata item within configured lookback => true
```

News provider/permission 必须进入 capability/preflight；Screeners 不直接调用 IB。

### 7.2 Float

V1 来源冻结为 `floatSharesBelow` native predicate，不返回伪造数值。当前 profile 的 `10360` 是硬 Start blocker。若未来 profile entitlement 允许该 filter，Definition 仍使用 canonical shares 输入；权限变化通过 capability refresh/preflight 反映，不改变 Definition binding。

## 8. Strategy SPEC Deployment 当前契约

1. `POST /spec/deployments`
   - body：`packageId`、`versionId`、`runtimeProfileKey`、`symbolOverride`、`runtimeOverride`；
   - 校验 package/version；
   - `symbolOverride` 进入 subscription binding、runtime state 和 deployment validation；
   - 返回 draft deployment。
2. `POST /spec/deployments/{deployment_id}/start`
   - 经过 broker-switch side-effect gate 和 Broker capability validation；
   - 非 running 时切换到 running，并确保 runtime/bootstrap task；
   - 已 running 时不会新建 deployment，但仍记录 started event。

Create 没有 idempotency key，每次都会生成新 `run_id` 和 deployment。Screeners Action 必须以 `screenerId:eventId:actionRevision` 原子持久化 action key，并关联返回 deployment ID；Start 可重试到 running，重复 started event 在 Screener Trace 内按 action key 合并。

## 9. 验证结果

| 检查 | 结果 |
|---|---|
| 旧 service/repository/routes/components/types 搜索 | PASS，无命中 |
| Contract fixture verifier | PASS |
| Frontend `npm run typecheck` | PASS |
| Backend `compileall` | PASS |
| 中英文 i18n JSON | PASS |
| 主仓库与 Frontend `git diff --check` | PASS |
| IB inactive profile validation | PASS，active broker 未切换 |
| 隔离 IB Runner health/manifest/connection | PASS |
| Scanner Catalog / two V1 scans | PASS |
| rows/concurrency/live errors | PASS，已记录精确限制和 code |
| RTH/Extended historical bars | PASS |
| Historical News metadata | PASS |
| Float current-profile permission | EXPECTED BLOCK，IB 10360 |
| Realtime current-profile availability | EXPECTED BLOCK，IB 10197 |
| Python pytest suite | NOT RUN：当前 checkout 未安装 pytest；Phase 0 verifier 为无第三方依赖脚本 |

## 10. Exit Gate 审核

- [x] 旧 Screener service/repository/routes/components/types 不存在；
- [x] V1 每个 Field 有 exact source/mode/error；
- [x] Scanner limits 来自 live capability evidence，不靠前端常量；
- [x] Definition adapter binding 不可修改、不可跨 Adapter 引用；
- [x] synthetic REST profile 通过公共结构验证，但 V1 无法 Start；
- [x] Strategy SPEC deployment contract 与 idempotency 缺口明确；
- [x] 无未决事实要求 Screeners 直接调用 IB。

Phase 1 可开始。Phase 2 必须把本报告中的 stable error、完整 snapshot、sequence、limit、News 和 Float capability 投影为 Broker SDK/Runner contract。
