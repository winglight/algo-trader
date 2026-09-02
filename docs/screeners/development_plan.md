# Screeners V1（IB）开发计划

状态：V1 Implementation Complete（Phase 0–9 已完成并提交；尚未推送 private image 或开启生产 Admin Preview。Phase 2/4/5 的外部 IB live/soak gate 因账户级原生 10197 无法由代码消除，经用户于 2026-08-11 明确授权不再作为提交阻塞；该限制及证据仍保留在验证报告中）
交付策略：先 contract/fixture，再 IB Adapter 与 Broker Runner，再独立服务和 Catalog，最后 Gateway/UI 与 Admin Preview
首个验收目标：Small Cap - High of Day Momentum 在 IB Paper 完成持续筛选、HOD 通知和手动/自动 Paper deployment

版本边界：本计划只授权 V1。V2 Alpaca 只有 [设计文档](./v2_design.md)，不在本计划中排期或实施。

## 1. 实施原则

1. 旧 Strategy Screener 前后端代码直接删除；不复制、不复用、不迁移、不兼容。
2. 先冻结 Adapter-neutral Logical Definition、Capability Profile、Physical Task 和 Broker Runner/SDK contract；Screeners 不得以直接 IB 调用补缺口。
3. 共享 Feature Engine 先补函数和 parity tests，再实现 RVOL preset。
4. 每个阶段都提供可独立回滚的 feature flag；若外部 IB 权限/会话门槛无法由代码消除，必须保留证据并由用户明确授权后才能豁免提交阻塞。
5. Admin Preview 是后端权限，不是纯前端隐藏。
6. private 与 public 的服务清单使用 negative tests 隔离。
7. 前端实时状态只用现有 WebSocket；任何轮询 fallback 都视为验收失败。
8. Cloud 仓库的实际代码修改必须遵守其 `AGENTS.md`：在非 `main` 分支开发，人工确认后才能合并；本文档本身位于 `algo-trader`。
9. V1 只实现 IB physical executor，但统一 Wizard/Preview/Results/Logs 不得包含 provider-specific 页面或按 Adapter 选组件。
10. 一个 Definition 的 `adapterBinding` 创建后不可变；不实现转换、兼容性分析、自动映射或跨 Adapter clone。
11. 一个 Definition 只允许一个 Primary Scan Code；其 IB native filter options 与 Scan Code 在一次请求中提交，custom condition 仅在返回候选后由 Screeners 后端执行。

## 2. 跨仓库改动范围

### 2.1 `ati-shared-sdk`

- 抽出/稳定共享 Formula Feature parser/compiler/evaluator/registry；
- 增加 `mean_by_session_time()`；
- 字段/函数 metadata 支持 key/name/description/signature/type/lookback；
- dependency/cycle/type/cost validation；
- Workflow/Screeners parity fixtures；
- 如通知 request contract 尚未共享，增加 vendor-neutral domain event schema。

### 2.2 `algo-trader`

- Broker SDK protocol/capability 扩展；
- Adapter-neutral Screener Capability Profile、Catalog/parameter schema 和 Physical Task contract；
- Broker Runner scanner stream/news/fundamental contract；
- 新 `src/screeners` 服务和数据库；
- 主 API typed client/routes/discovery/WebSocket bridge；
- private env/run/Docker/Watchdog；
- local license/feature projection/admin guard；
- Desktop/Mobile frontend；
- 统一 Wizard 的 schema renderer、创建入口 Adapter context 和 semantic notices；
- 旧 Strategy Screener 入口、路由和运行接线的一次性移除；
- 文案、测试、runbook。

### 2.3 `cloud`

- service key/entitlement/rollout policy；
- admin plan、runtime allowed services；
- Membership Plan Editor service catalog；
- plan save backend validation；
- runtime lease tests；
- 普通会员/Marketing 不暴露。

### 2.4 `algo-trader-ib` / public

不增加功能文件。只在必要时增加/维护“不得包含 Screeners”类验证；public compose、installer、env、Watchdog 和 image list 保持无 Screeners。

### 2.5 明确排除的 V2 工作

以下不属于任何 V1 Phase/PR：Alpaca Adapter Screener 实现、Alpaca REST Discovery executor、IEX/SIP field mapping、Alpaca rate/quota manager、Basic/付费 entitlement probe、Alpaca preset 和 Alpaca E2E。V1 只提供可复用 contract 和 synthetic fixture，不连接 Alpaca API。

## 3. 阶段总览

| Phase | 目标 | 主要输出 | Exit Gate |
|---|---|---|---|
| 0 | 清理旧代码并冻结新契约 | 删除旧实现、Adapter-neutral schema、IB fixtures | 旧代码不存在且外部事实可验证 |
| 1 | Shared Formula Engine | 函数 registry、RVOL 函数、parity | 共享语义测试通过 |
| 2 | Broker SDK、IB Adapter 与 Runner 数据面 | scanner stream、capability、IB lifecycle、news/metadata | Screeners 无需 IB import |
| 3 | Screeners service skeleton | env/log/db/registry/health | 独立服务约定通过 |
| 4 | Capability + Catalog + compiler + preview | 统一 Wizard contract、IB mapping、逐步 Trace | V1 Definition 可完整 compile/preview |
| 5 | Realtime runtime | session、单 Primary Scan、enrichment、本地 custom filter、HOD | 连续 IB Paper 稳定运行 |
| 6 | Notifications + deployment | browser/Telegram、manual/auto Paper | 幂等/风险门禁通过 |
| 7 | Gateway + Admin/会员 | typed proxy、WS、三重 gate | 普通用户完全不可见/不可调用 |
| 8 | Desktop/Mobile UI | 面板、Modal、Wizard、mobile summary | 无 polling、响应式验收 |
| 9 | Private deploy + public exclusion | Compose/Watchdog/runbook/negative tests | Admin Preview 可发布 |

## 4. Phase 0 — 删除旧代码并冻结新契约

### 4.1 任务

- 直接删除 `src/strategy/screener_service.py`、`screener_repository.py` 及 resources/lifecycle 接线；
- 删除 Strategy routes 中旧 Screener metadata/run/results/AI 路由和辅助函数；
- 删除 Strategy model/repository/config 中仅供旧 Screener 使用的分支；
- 删除 Strategy Editor 的 screener template/form/API，以及 `ScreenerDetailPanel`、`ScreenerResultsPanel`、相关 thunk/type/i18n；
- 删除旧 Screener 专属测试和失效文档；
- 保存 active IB Paper manifest/capability 脱敏 fixture；
- 调用 Broker Runner 现有 scanner parameters/data，保存脱敏 golden samples；
- 验证 scanner stream 所需底层 adapter 能否提供增量/完整 snapshot；
- 验证实际 subscription/row limit 和错误码，写入 adapter capability；
- 验证 `TOP_PERC_GAIN` 及 V1 native filter 精确 key/operator；
- 验证 `float_shares` 精确来源，不接受 proxy；
- 验证 news providers/permission/无权限错误；
- 验证 extended/RTH historical bars 与 session volume；
- 记录 Strategy SPEC 手动创建/启动 deployment 的当前 API、symbol override、idempotency 缺口；
- 冻结 `screeners.definition.v1`、不可变 `adapterBinding`、`ScreenerCapabilityProfile`、normalized Physical Task、Redis envelope 和错误 code namespace；
- 增加 synthetic REST adapter profile/plan fixture，只验证通用 contract，不调用或实现 Alpaca。

### 4.2 文件/证据

建议新增：

```text
tests/screeners/fixtures/ib_scanner_capabilities.json
tests/screeners/fixtures/ib_scanner_parameters_sample.xml
tests/screeners/fixtures/ib_scanner_snapshots.json
tests/screeners/fixtures/ib_news_and_float_samples.json
tests/screeners/fixtures/synthetic_rest_adapter_capability.json
docs/screeners/phase-0-baseline-review.md
```

fixtures 必须脱敏，不含账户、host、client ID、token、完整 provider article。

### 4.3 Exit Gate

- 仓库搜索确认旧 Screener service/repository/routes/components/types 已不存在；
- V1 所需每个 Field 有 exact source/mode/error；
- Scanner 限制来自 capability，不靠前端常量；
- Definition adapter binding 不可修改、不可跨 Adapter 解析 Field；
- synthetic REST profile 能通过 schema，但无法在 V1 Start；
- deployment contract 明确；
- 无未决事实需要 Screeners 直接 IB 调用。

## 5. Phase 1 — 共享 Formula Feature Engine

### 5.1 任务

- 从 Workflow runtime 中抽出可独立调用的 Formula Feature contract；
- 保留现有 `formula_feature_expression.v1` 兼容性；
- 建立 Base Field/Function metadata registry；
- 支持 `+ - * /`、常量、括号、allowlisted functions；
- 实现依赖拓扑排序、cycle/type/missing validation；
- 增加 `mean_by_session_time(series, sessions)` 及 session context；
- 定义除零、missing、insufficient history、timezone/session calendar 语义；
- 增加 AST/cost/lookback 限额；
- 暴露 registry search DTO 给 Screeners Catalog normalizer。

### 5.2 测试

- parser 拒绝 import/attribute escape/lambda/comprehension/assignment；
- arithmetic/parentheses/type；
- A -> B -> C dependency；
- A -> B -> A cycle path；
- RVOL 20-session known fixture；
- early close/DST/missing session；
- Workflow 与 Screeners evaluator 相同输入逐值相等；
- lookback/cost budget 拒绝。

### 5.3 Exit Gate

- RVOL 不存在 Screeners 特殊分支；
- Workflow 现有 Formula feature 行为无回归；
- Registry 能返回 key/name/description/signature/types。

## 6. Phase 2 — Broker SDK、IB Adapter 与 Broker Runner 数据面

### 6.1 Broker SDK

建议修改：

```text
packages/broker-sdk/src/algo_trader_broker_sdk/adapter.py
packages/broker-sdk/src/algo_trader_broker_sdk/capabilities.py
packages/broker-sdk/src/algo_trader_broker_sdk/dto.py
tests/broker_sdk/test_sdk_contract.py
```

增加 Adapter-neutral `supports_screener/screener` capability、通用 Discovery Source/Physical Task DTO、scanner async iterator contract、snapshot DTO 和 capability projection；provider 原生 scanner 支持只由 `native.scanner` 描述，不再增加重复的顶层开关。按 Phase 0 结果增加 vendor-neutral news/fundamental DTO。新增字段使用安全默认 false/none，protocol minor version按 SDK 规则更新。通用 DTO 不出现 `ib_async` 类型或 Alpaca REST path。

### 6.2 IB Adapter

建议修改：

```text
adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper/adapter.py
adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper/client.py
adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper/exceptions.py
adapters/packages/ibkr-paper/tests/test_adapter.py
adapters/packages/ibkr-paper/tests/test_client.py
adapters/packages/ibkr-paper/tests/test_contract.py
```

任务：

- 实现 `stream_scanner_data()` async iterator 和强类型完整 snapshot；
- 监听 `reqScannerSubscription` update event，以有界 latest-only queue 做背压；
- iterator close/cancel/disconnect 时解绑 callback，并保证 IB cancel exactly once；
- 一次性 `request_scanner_data()` 复用 iterator，首个 snapshot/timeout 后关闭；
- 收紧 ScannerSubscription 属性映射，拒绝未知 key/type/enum；
- 标准化 TagValue、contract identity、rank 和 received timestamp；
- 增加 `native.scanner` capability/limits/verifiedAt；
- 把 IB scanner validation/limit/permission/pacing/disconnect 错误映射到稳定 Broker code；
- 原始 XML 和请求日志执行长度限制及脱敏；
- 明确 Runner 负责重建 subscription，Adapter 不创建重复重订阅任务。

### 6.3 Broker Runner

建议修改：

```text
src/broker_runner/application.py
src/broker_runner/stream_manager.py
tests/broker_runner/**
```

任务：

- `POST /broker/streams/scanner`；
- stream snapshot envelope/sequence/retry/cancel；
- manifest `native.scanner`；
- owner metadata/heartbeat/孤儿回收；
- active broker change blocker projection；该操作不修改 Screener adapter binding；
- news/fundamental query；
- 非支持 adapter 稳定 `scanner_not_supported`；
- OpenAPI schema 和 docs；
- current `/broker/scanner/data` backward compatibility。

### 6.4 测试

- full snapshot replace、rank、symbol/conId identity；
- sequence monotonic/gap；
- cancel closes IB request exactly once；
- reconnect recreates stream without duplicate publisher；
- owner expiry cleanup；
- active broker change stops/rejects bound active scanner，但不转换 Definition；
- Sim/Alpaca/ProjectX/CCXT unsupported；
- secret redaction；
- limit capability/error；
- scanner endpoint only invokes active adapter through Runner。
- IB update callback 每次生成完整 replace snapshot；
- latest-only queue 背压不会阻塞 callback；
- snapshot/stream 共用实现且没有遗留 subscription；
- 未知 subscription 属性不会被任意 `setattr` 到 IB object；
- IB native error fixture 映射为稳定 Broker code。
- synthetic REST Physical Task 只做 schema/normalization contract test，不实现或访问 Alpaca。

### 6.5 Exit Gate

用一个独立 test consumer 仅通过 Runner REST + Redis 完成两个 scanner snapshots 和 realtime price；consumer 无 IB/vendor import。

## 7. Phase 3 — Screeners service skeleton

### 7.1 新目录

```text
src/screeners/
  __init__.py
  application.py
  settings.py
  schemas.py
  repository.py
  service.py
  compiler.py
  catalog.py
  runtime.py
  broker_runner_client.py
  stream_consumer.py
  trace.py
  actions.py
  routes/
```

新增：

```text
config/screeners_service.env.example
scripts/env/generate_screeners_env.py
tests/screeners/
```

### 7.2 任务

- FastAPI factory/lifespan；
- unified logging/request ID；
- MariaDB engine/repositories；
- Redis manager/pubsub；
- service registrar/metadata；
- Broker Runner/Strategy Spec discovered clients；
- `/healthz`、`/readyz`、`/capabilities`；
- 7-day retention job；
- settings validation；
- no-direct-IB architecture test。

### 7.3 数据库

- 在 `data/algo_trader.sql` 增加 `screeners_*` tables/indexes；
- repository 不在 production startup 临时发明 schema；初始化 SQL 是唯一正式 schema；
- test repository 可使用项目既有 MariaDB fixture；
- 所有 JSON 字段 canonical serialization；
- timestamps 存 UTC，Definition session 保留 IANA timezone。

### 7.4 Exit Gate

- `./scripts/run/backend.sh screeners` 可启动；
- registry 中出现 `screeners` 和正确 metadata；
- log 在 `logs/screeners_service`；
- 依赖缺失时 health/ready 语义正确；
- retention dry-run 和 cleanup 测试通过。

## 8. Phase 4 — Capability、Catalog、Compiler 与 Preview

### 8.1 Capability Profile

- 从 Broker manifest/probe 生成统一 `ScreenerCapabilityProfile`；
- 暴露 Adapter cards、step controls、limits、coverage、semantic notices 和 Catalog versions；
- notice 只包含稳定 code/i18n key/values，不下发 HTML/JSX；
- V1 只有 IB `supported=true`，其余 Adapter 返回安全的 unsupported reason；
- synthetic REST profile 验证 `INTERVAL` Physical Task 可表达，但 V1 Start 必须拒绝；
- contract test 禁止前端/Definition 依赖 vendor API 名称。

### 8.2 Catalog

- 每日 scheduler + timezone 配置 + Redis 单实例锁/续租；
- 仅通过 Runner `scanner/parameters` 拉取，保存 adapter/version/fetchedAt 证据；
- 安全 XML parser，原子解析 Scan Code、Native Field、Instrument、Location；
- 同源 `sourceSha256`、不可变版本、Scan Code/Field 同事务切换；
- key/name/description/type/operator/enum/compatibility normalizer/override；
- unchanged 只更新 `lastCheckedAt`，changed 才生成版本；
- 空目录/重复 key/关系缺失/数量异常下降拒绝激活；
- 失败重试、last-known-good、48h stale 告警与后台静默刷新；Catalog 状态不得阻断已保存 Definition 的 Preview/Start/Runtime；
- 管理员 `POST /catalog/refresh` + Idempotency-Key + WS 状态；
- 管理员 override CRUD、不可变 key、tombstone/audit、unverified runtime validation；
- search index/API；
- 3-char/limit server validation；
- kind/compatibility filters；
- stale/unavailable item 仅用于 authoring 诊断；运行时使用 Definition 固化值并由 Broker Adapter 返回真实 validation error。

IB Scan Code 在共享 Catalog 中归一为 `kind=discovery_source + nativeKind=ib_scan_code`；前端不得查询 provider-specific `scan_code` kind。

Catalog 测试至少覆盖：相同 XML 不生成新版本、Scan Code/Field 不会跨版本混用、两个实例只执行一次 fetch、锁失效接管、恶意/超大 XML 拒绝、IB 无描述 fallback、override 保留、异常数量下降不激活、三次失败继续使用上一成功版本、无成功版本返回 503、手动刷新幂等且前端无轮询。

### 8.3 Definition/Compiler

- CRUD + immutable revision + CAS；
- Create 固化 adapter binding，PATCH/compile 拒绝修改、跨 Adapter Field 或跨 Adapter Catalog item；
- 9-step schema；
- 单 Primary Scan Code schema 与 all-filter AND；
- native scanner field planning，同一 scanner request 的 filter options 映射；
- custom feature compile/DAG；
- runtime task plan；
- capability/cost/subscription preflight；
- Logical Definition -> normalized Physical Task compiler；
- V1 preset seed。

### 8.4 Preview

- `POST previews` 返回 202；
- preview worker/lifecycle/cancel；
- throughStage；
- per-stage count/Top 10；
- per-symbol input/output/reason/error；
- actions always disabled；
- WS progress/result；
- details paginated。

### 8.5 Exit Gate

管理员能通过 API 创建 V1 preset draft，完整 compile，并在 IB Paper 做 Discovery -> Fields -> Custom Fields -> Filters Preview；每步 trace 可解释。

## 9. Phase 5 — 实时 Runtime

### 9.1 任务

- session calendar/start/end/recovery；
- Primary Scan stream handle/当前集合；
- conId identity 与 snapshot replacement；
- candidate TTL/lifecycle；
- on-enter snapshot/history/news/float enrichment；
- historical cache/single-flight/rate budget；
- realtime price stream attach/detach；
- Feature DAG incremental evaluation；
- filters and Watch Set；
- HOD history seed/realtime detector/cooldown；
- DEGRADED/RECOVERING/ERROR；
- restart recovery and active broker change gate；Definition binding 始终不变；
- summary/event/trace Redis publish。

### 9.2 速率与资源控制

- scanner stream 数不超过 adapter/local limit；
- market streams 按 symbol/reference 复用，不为每个 filter 重复开；
- historical request single-flight + bounded concurrency；
- candidate exit 时延迟 detach，避免抖动；
- Trace payload 限长；
- UI summary coalesce；
- active Definition limit。

### 9.3 测试

- session open/close/DST/holiday fixture；
- primary-scan membership churn + TTL；
- PENDING 不变 FAIL；
- field update requalification；
- HOD seed 防假事件；
- min break/cooldown/repeat；
- stream gap/reconnect；
- process restart recovery；
- adapter disconnect/active broker change；
- concurrent Definitions resource limit；
- 4 小时 IB Paper soak（无 orphan stream、无 sequence regression、内存稳定）。

### 9.4 Exit Gate

V1 preset 在 IB Paper 一个完整 active session 持续运行，逐 Stage counts 与最终 events 可追溯；Stop 后 Runner 无 orphan stream。

## 10. Phase 6 — Notification 与 Deployment

> 历史阶段说明：本节记录已完成的 V1 通知和手动固定 Symbol Deployment 集成。原 `AUTO_PAPER` 按事件创建普通 Deployment 的路径已被后续设计废弃，不作为继续开发目标。新的自动执行仅有设计，参见 [SCREENER_ONE_SHOT Deployment](./screener-one-shot-deployment-design.md)，本开发计划不包含其实施任务。

状态：**COMPLETED**。实现与验证证据见
[Phase 6 验证报告](./phase-6-notification-deployment-validation.md)。

### 10.1 Notification

- 新 module key `screeners` 加入现有 Notification Settings；
- request event -> dispatcher；
- browser default true；
- Telegram availability projection/optional enable；
- channel idempotency/retry/result trace；
- Screeners 不读取/返回 secret。

### 10.2 Strategy SPEC deployment

建议增加内部幂等接口或扩展现有接口：

```http
POST /internal/spec/deployments/from-screener-event
```

请求包含 package/version/template、symbol identity、eventId、definition revision、actor、Paper-only、Idempotency-Key。服务端再次执行 package/capability/risk/active-duplicate guard。

### 10.3 测试

- browser allowed/denied/unavailable；
- Telegram unconfigured/configured/failure；
- same event retry does not duplicate；
- manual deployment success；
- auto Paper success；
- Live auto blocked；
- stale/invalid version blocked；
- active duplicate/max concurrent blocked；
- deployment created but no immediate order assertion；
- audit actor/source chain。

### 10.4 Exit Gate

一次 HOD event 产生一次浏览器通知，并能手动创建指定 Strategy SPEC Paper deployment；启用 auto 后重复 event 不重复创建。

## 11. Phase 7 — Gateway、会员与管理员权限

### 11.1 Local Gateway

建议新增/修改：

```text
src/server/screeners.py
src/server/routes/screeners.py
src/server/application.py
src/server/resources.py
src/server/config.py
src/server/license.py
src/server/middleware.py
src/server/routes/websocket.py
src/server/websocket.py
```

任务：

- discovered typed Screeners client；
- external REST proxy/models/error mapping；
- service license + platform admin + feature guard；
- system/license feature projection；
- Redis -> existing WebSocket bridge；
- snapshot on explicit subscription/reconnect；
- OpenAPI；
- no static service URL fallback。

### 11.2 Cloud（非 main 分支实施）

建议修改：

```text
backend/src/cloud_platform/state.py
backend/src/cloud_common/plans.py
frontend/src/App.tsx
tests/test_cloud_platform_local_environment_rebind.py
tests/**membership**
```

任务：

- `screeners` service catalog；
- `local_trading.screeners.enabled`；
- admin-only rollout policy；
- admin plan/runtime allowed services；
- ordinary plan save validation；
- Plan Editor disabled Hint；
- lease issue/renew/heartbeat preservation；
- no Marketing ordinary benefit。

### 11.3 权限测试矩阵

| Deployment flag | Lease admin | Service allowed | Expected |
|---:|---:|---:|---|
| 0 | 1 | 1 | hidden + route unavailable |
| 1 | 0 | 1 | hidden + 403 |
| 1 | 1 | 0 | hidden + service 403 |
| 1 | 1 | 1 | visible + authorized |

另测 lease expire/revoke、heartbeat 更新、伪造 local role、直接 service port、missing registry。

### 11.4 Exit Gate

平台管理员获得正确 lease；普通 Free/Research/Pro 用户在后端、Desktop、Mobile、WS 均无法访问。

## 12. Phase 8 — Desktop/Mobile Frontend

### 12.1 Desktop

建议新增：

```text
frontend/src/features/screeners/components/ScreenersPanel.tsx
frontend/src/features/screeners/components/ScreenerRow.tsx
frontend/src/features/screeners/components/ScreenerDetailModal.tsx
frontend/src/features/screeners/components/ScreenerWizard.tsx
frontend/src/features/screeners/components/AdapterContextBanner.tsx
frontend/src/features/screeners/components/DynamicParameterForm.tsx
frontend/src/features/screeners/components/SemanticNotice.tsx
frontend/src/features/screeners/components/StagePreview.tsx
frontend/src/features/screeners/components/TraceTable.tsx
frontend/src/features/screeners/**.module.css
frontend/src/services/screenersApi.ts
frontend/src/services/screenersRealtime.ts
frontend/src/store/slices/screenersSlice.ts
frontend/src/store/thunks/screeners.ts
```

修改 `DashboardPage.tsx`，在 `StrategiesPanel` 下条件挂载。复用 `PanelCard`、`Modal size=xl`、`FieldHelp`、现有按钮/状态颜色/错误 Toast。

`ScreenerWizard` 固定四步：Basics & Screening Conditions、Custom Fields、Event Detector、Review & Save；controls/options/notices 由 Capability Profile/Catalog schema 驱动。V1 IB 只是第一份 profile，不创建 `IBScreenerForm`。Adapter 在 Create card 选择后永久锁定；不提供 change/convert/compatibility/clone-to-adapter 操作。

### 12.2 Mobile

修改 `MobileMonitorPage.tsx/module.css`：Strategies module 中增加精简 section/bottom sheet；不加载 Wizard。保持 480px frame、safe-area、触摸目标和现有 card style。

### 12.3 请求/实时测试

- invisible feature 不 import/mount/fetch/subscribe；
- panel visible 只 fetch summary；
- closed modal 不 fetch details/logs；
- hidden tab 不 fetch；
- logs/results cursor pagination；
- WS reducer sequence/out-of-order/gap；
- reconnect only one snapshot；
- source test 禁止 `setInterval`/poll loop；
- close abort/unsubscribe；
- dirty modal X/backdrop/Escape 统一 confirm。
- IB profile 和 synthetic REST profile 渲染相同 step/component tree，只改变 controls/notices/limits；
- source test 禁止 `IBScreenerForm`、`AlpacaScreenerForm`、vendor API 字符串和按 provider 选择页面；
- Adapter context 只在创建入口呈现，Wizard 不逐页重复；真实 BLOCKING notice 阻断 Next/Start；
- adapter binding 修改请求在 client/server 都被拒绝。

### 12.4 可访问性/响应式

- Combobox keyboard/ARIA/3-char hint；
- status 不仅靠颜色；
- table 小屏 horizontal/stack；
- modal focus trap/top modal escape；
- 320/375/480/720/desktop widths；
- 中文/英文长 key/description；
- reduced motion。

### 12.5 Exit Gate

Desktop 每个 Screener 独占一行并实时更新；Mobile 显示精简数据；全流程无 API polling，样式与现有页面一致。

## 13. Phase 9 — Private 部署、public 排除和发布

### 13.1 Private

新增/修改：

```text
docker/Dockerfile.screeners
docker/docker-compose.yml
scripts/run/backend.sh
scripts/env/generate_all_envs.sh
tools/service_watchdog.py / watchdog env
APP_MANAGED_SERVICES / OPTIONAL_DISCOVERY_SERVICES
```

`screeners-service` depends on Redis/MariaDB/Broker Runner health；不依赖 frontend。主 backend 将 Screeners 视为 optional。日志/数据挂载遵守现有服务。

### 13.2 Public negative controls

增加测试断言：

- `algo-trader-ib/docker-compose.yml` 无 `screeners-service`/8116；
- `setup_and_run.sh` 无 Screeners service/image；
- public env sync allowlist 无 screeners env；
- public image build list无 Screeners image；
- public Watchdog target 无 Screeners；
- public runtime feature projection false；
- public ordinary/admin browser 不请求 `/screeners`（feature disabled）。

### 13.3 Rollout 顺序

1. 合并 shared SDK；
2. 发布/安装更新后的 Broker SDK/Runner；
3. 部署 Screeners service，feature 仍 false；
4. 执行 schema migration/Catalog refresh；
5. 部署 Gateway/frontend/Cloud lease 支持；
6. 对单个平台管理员环境开启 private feature；
7. IB Paper Preview；
8. 连续 session soak；
9. 开浏览器通知；
10. 开手动 deployment；
11. 最后单独开启 auto Paper；

auto deployment 应最后单独开启。

### 13.4 回滚

- 先 disable auto action；
- stop active Screeners，确认 Broker Runner streams 已清理；
- feature projection false，前端隐藏；
- 保留 Definition/Trace/database；
- 回滚 Gateway/frontend/service image；
- 不恢复旧 scheduler；若新服务回滚，Screeners 功能保持关闭，等待修复后再启用；
- 不回滚 Broker SDK 新增的安全默认 capability fields；
- 不 DROP 新表。

## 14. 完整测试矩阵

### 14.1 Unit

- schemas/settings/catalog parser/search；
- compiler/AND/single-primary/native-filter-options；
- formula dependency/RVOL；
- lifecycle/TTL/HOD；
- trace redaction/retention；
- idempotency/action guards；
- permission/feature projection。

### 14.2 Contract

- broker SDK protocol/manifest；
- Screener Capability Profile/Logical Definition/Physical Task JSON schema；
- Broker Runner OpenAPI + stream envelope；
- Screeners OpenAPI/error schema；
- Redis event JSON schema；
- Strategy Spec internal action；
- Notification request；
- Cloud runtime lease。

### 14.3 Integration

- MariaDB repositories/migration/index；
- Redis real pub/sub；
- service registry discovery/re-registration；
- Runner scanner -> Screeners -> Gateway WS -> frontend reducer；
- event -> notification；
- event -> deployment；
- restart/reconnect/active broker change，且 Definition binding 不变。

### 14.4 Frontend

- API mapping/error；
- panel row/empty/degraded；
- Wizard each step；
- capability-driven controls/limits/semantic notices；
- IB 与 synthetic REST profile 使用同一组件树；
- adapter binding immutable/no conversion UI；
- search debounce/abort；
- preview WS；
- tab lazy load；
- modal dismissal；
- Mobile section；
- i18n；
- no polling source/runtime test。

### 14.5 E2E/Soak

- IB Paper real Catalog；
- V1 preset preview；
- full session runtime；
- HOD fixture/real event；
- browser notification；
- Telegram sandbox/test chat；
- manual/auto Paper deployment；
- 4h minimum soak，发布前至少一次完整 active session；
- stop/restart no orphan subscriptions；
- public install regression。

## 15. Definition of Done

只有全部满足才算 V1 完成：

- 新服务符合 logs/env/run/Docker/registry/discovery/database/health 约定；
- Screeners 源码无直接 IB/vendor 接入；
- active IB 才能运行，其他 adapter 文案和错误一致；
- Logical Definition、Capability Profile 和 Physical Task contract 不含前端 provider page 分支；
- 一个 Screener 永久绑定一个 Adapter，不能混用、转换或跨 Adapter clone；
- IB Adapter 长期 scanner iterator、完整 snapshot、cancel-once、错误归一化和 capability contract 通过；
- Catalog 每日从同源 XML 原子更新 Scan Code/Native Field，失败保留上一版本，3-char search、key/name/description/Hint 可用；
- 单 Primary Scan Code；IB native filters 与 scan code 一次提交；custom filters 在 Screeners 后端执行且固定 AND；
- Custom Field 复用共享 engine，RVOL parity 通过；
- 每个 Stage Preview/Trace 完整，7 天清理有效；
- V1 preset 可编辑并持续运行，正确产生 HOD event；
- browser/optional Telegram 通知；
- 已实现手动 fixed-Symbol Strategy SPEC；旧 auto 路径仅作历史兼容，后续自动化以 one-shot 设计为准；
- Desktop 行式面板、统一 Modal、Mobile 简版；
- 统一四步 Wizard 由 profile/schema 驱动，V1 无 IB 专用 Form/Page；
- 前端无轮询；隐藏区域不预加载；
- 普通用户完全隐藏且 API 403；平台管理员 private 可用；
- Cloud 会员配置已识别 service/entitlement/admin policy；
- public 不安装、不运行、不监控 Screeners；
- 旧 Screener 前后端代码已删除；
- 自动化测试、IB Paper 验收、runbook 和回滚演练完成。

V1 完成不包括 Alpaca。任何 Alpaca API 调用、REST executor、IEX/SIP mapping 或 Basic/付费 quota 实现都必须留待另行批准的 V2 计划。

## 16. 建议的首批 PR/变更批次

为降低跨仓库耦合，建议按以下批次提交，不做一个超大变更：

1. `algo-trader`: delete old Screener backend/frontend code；
2. `ati-shared-sdk`: Formula engine extraction + RVOL function + parity tests；
3. `algo-trader`: broker SDK scanner contract + capability fixtures；
4. `algo-trader`: IB Adapter scanner iterator、参数映射、capability 和 error normalization；
5. `algo-trader`: Broker Runner scanner stream/news/metadata；
6. `algo-trader`: Screeners skeleton + schema + registry/env/log；
7. `algo-trader`: Catalog scheduler/override/compiler/preview；
8. `algo-trader`: runtime/HOD/trace；
9. `algo-trader`: notification/deployment；
10. `cloud` feature branch: membership/admin lease/policy；
11. `algo-trader`: Gateway/WS/permission projection；
12. `algo-trader/frontend`: Desktop/Mobile；
13. `algo-trader` tests + `algo-trader-ib` negative verification: private release/public exclusion。

每批次都应更新本目录中的进度记录或单独 verification report，记录实际命令、结果、未完成项和风险；不得用文档勾选代替测试证据。
