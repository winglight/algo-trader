# Alpaca Paper Adapter 与 Broker 切换开发计划

> 文档状态：Phase 3 已验收；Phase 4 本地开发完成，等待审核
> 关联设计：[alpaca_paper_adapter_design.md](alpaca_paper_adapter_design.md)  
> 基线：`alpaca_adapter`（从 `main@dc52e23f171ce51013426e818aa79763087f5788` 创建），2026-07-15  
> 计划原则：渐进、可回退、小批次合并；任何阶段都不能跳过人工审核闸门。

## 1. 总体执行规则

### 1.1 每阶段的强制人工审核闸门

每个阶段必须严格执行：

1. 基于当时最新 `main` 重新扫描相关代码、测试和配置。
2. 生成本阶段《设计/修改方案》，列出文件级 change list、协议/API/schema 变化、测试清单、部署/运行命令、回滚方法和已知风险。
3. 将方案提交人工审核，阶段状态标记为 `WAITING_FOR_APPROVAL`。
4. **只有收到明确的书面“本阶段批准开发”后**才能修改生产源码。
5. 开发完成后执行阶段验证，输出证据和偏差说明，再请求阶段验收。
6. 未验收不得进入下一阶段；不能以“后续补测”替代 gate。

本文获批只代表总体方向获批，不等于后续阶段自动获批。

### 1.2 变更控制

- 每阶段一个独立分支/PR，默认 `codex/` 前缀；不把多个阶段压在一个大 PR。
- 每个 PR 可独立部署或保持 feature flag 关闭。Phase 1 的 schema/API 硬切换是唯一例外：它可以独立发布，但必须按其维护窗口一次性部署，不能滚动运行新旧版本。
- 不删除旧 entrypoint、旧 Sim/IB 行为，直到兼容观测期结束且另有审核。
- 不引入 fallback。需要兼容期时采用明确 adapter/profile 配置和可观测错误。
- IBKR 与 Alpaca 均在核心仓库 `adapters/` Git submodule 对应的统一 `algo-trader-broker-adapters` 仓库开发，远程固定为 `git@github.com:winglight/algo-trader-broker-adapters`；每个 adapter 使用独立 package、wheel、版本和 release tag。涉及集成的阶段分别提交 core PR 与 adapters-repo PR，并锁定 adapters commit pointer 和兼容版本。
- 预计总工期为 9–15 周，取决于 Orders 破坏性 schema 切换、IB 迁移 parity/soak、外部仓库发布、真实 Alpaca Paper 验证和人工审核时长；人工等待不计开发工时。

## 2. 阶段总览

当前执行状态：Phase 0、Phase 1、Phase 2、Phase 3 均为 `ACCEPTED`。Phase 4 第 16 节 12 项审核结论已确认，获批的本地源码、自动测试、wheel/SBOM 和默认关闭集成已完成，状态为 `LOCAL_DEVELOPMENT_COMPLETE_PENDING_REVIEW`。adapters 远程推送、package/release 发布、真实凭据 probe、行情 shadow、Paper 订单、完整交易日 soak 和生产 package provider 激活仍未授权。

| 阶段 | 目标 | 预计开发 | 对现有交易行为影响 | 是否可并行 |
| --- | --- | ---: | --- | --- |
| 0 | 基线固化与切换安全规则确认 | 2–3 天 | 无 | 否 |
| 1 | Orders adapter 字段硬切换与可发布 Broker SDK | 10–15 天 | 破坏性清空订单历史；运行行为保持一致 | 部分 |
| 2 | Profile registry 与单 profile 启动兼容 | 5–8 天 | 默认仍走原 adapter | 部分 |
| 3 | 建立统一 adapters 仓库并渐进迁移 IBKR Paper | 8–12 天 | 默认仍走核心内旧 IB | 部分 |
| 4 | 同仓新增 Alpaca，并接入 Runner 做 shadow 验证 | 10–15 天 | feature flag 关闭 | 是 |
| 5 | 受控 adapter 切换后端 | 7–10 天 | 新增控制面，默认关闭 | 否 |
| 6 | 顶部栏切换 UI | 4–6 天 | feature flag 关闭 | 部分 |
| 7 | Public 多 adapter 安装与发布 | 5–8 天 | 新安装路径变化 | 部分 |
| 8 | 端到端验收、灰度与文档收口 | 5–8 天 | 审核后启用 | 否 |

## 3. Phase 0：基线固化和可行性确认

### 开始前设计/修改方案与人工审核

输出 `phase-0-baseline-review.md`，至少包含当前 commit、dirty files、协议调用图、order ID 类型审计、策略/挂单/持仓预检数据源、watchdog action 验证方案。人工确认 Alpaca V1 **不含 futures** 后才能开始。

### 阶段目标

为后续增量修改建立可重复的回归基线，不修改交易行为。

### 修改范围

- 只新增测试清单、fixture/characterization test 和运行文档。
- 固化 Sim 与 IB manifest、capabilities、下单、订单事件、行情流的现状。
- 明确可用于切换预检的 authoritative 数据源；发现缺失时列入 Phase 5，不在本阶段临时拼接。

### 并行流程

不并行。先得到可信基线，避免多个阶段在未知现状上同时修改。

### 验证方法

- `conda run -n py311 pytest tests/broker_runner -q`
- Orders、Account、Market Data 与 Runner 的 focused contract tests。
- `./scripts/run/frontend.sh check` 仅作前端基线，不改前端。
- 记录当前 Sim/IB manifest JSON、capability JSON 和典型 order event golden samples（脱敏）。

### 部署/运行说明文档

新增“Phase 0 基线验证”文档，只运行测试，不重启服务。若必须本地验证服务，遵循现有脚本；容器启停只通过 service-watchdog，不直接执行 Docker CLI。

### 完成/退出条件

- 基线测试可重复通过。
- futures 范围修正已由人工签字确认。
- 所有后续兼容变更都有对应回归测试位置。

## 4. Phase 1：Orders 字段硬切换与 Broker SDK

### 开始前设计/修改方案与人工审核

以 [order_adapter_schema_design.md](order_adapter_schema_design.md) 为基础，执行已经冻结的 [Phase 1 最终实施方案](phase-1-orders-sdk-implementation-plan.md)。最终方案包含文件级 change list、破坏性 reset 清单、DTO/API/event rename、JSON schema、SDK 版本、re-export 方案、semantic version policy、watchdog 维护窗口和测试数据库演练设计；人工明确批准 Phase 1 后才能开发。

### 阶段目标

删除 Orders 领域的 IB 专属持久化/API 命名，建立通用 adapter 标识和弹性 metadata，并发布外部 adapter 可依赖的稳定 Broker SDK；Sim/IB 交易语义保持一致，但不保留旧订单数据和旧字段兼容。

### 修改范围

- `orders` 删除 `ib_order_id/ib_perm_id/ib_open_close`，增加 `adapter_id/adapter_order_id/adapter_order_ref/adapter_metadata`。
- `order_fills.exec_id` 改为带 adapter scope 的 `adapter_execution_id`，增加 `adapter_metadata`。
- 同步修改 `data/algo_trader.sql` 与 `public/algo_trader.sql`。
- 新增必须显式确认的 `scripts/maintenance/reset_order_adapter_schema.py`；不回填、不双写、不保留 legacy view。
- `OrderRecord`、repository/service/API/events/logs/tests 全部使用通用字段；取消和修改使用 `adapter_id + adapter_order_id`。
- `ib_open_close` 的通用语义由 `position_effect` 表达，native 值只进入经过校验的 metadata。
- 新增 `packages/broker-sdk/` 的独立构建配置、protocol、DTO、errors、metadata validator、contract test kit。
- `OrderResult`、`TradeUpdate` 携带 adapter identity 和字符串 native IDs；审计 JSON、URL path、事件匹配和前端展示。
- capability 安全默认改为 false，现有 adapter 显式声明支持项。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker` 可作为 SDK import re-export，但不提供旧 `ib_*` 字段 property/JSON alias。
- 增加 protocol/SDK major version 到 manifest。

不修改 Runner 启动选择、UI 和安装脚本。

### 并行流程

部分并行，但必须按依赖顺序：

- A：新 schema、model/repository 与 reset 工具。
- B：SDK DTO、metadata validator 和 contract tests。
- C：API/service/events/tests rename，可在 A/B schema 冻结后展开。

数据库 reset 演练和最终全链路合并必须串行。合并前必须在同一分支执行完整 Orders/Broker Runner 回归，不能各自只测局部。

### 验证方法

- Schema inspection 确认 orders/order_fills 无 `ib_*` column/index。
- reset 工具无显式确认参数时拒绝执行；隔离数据库可清空关联数据并重建新 schema。
- 相同 adapter order ID 可在不同 adapter 下共存，同一 adapter 下被唯一约束拒绝。
- metadata schema/version/64 KiB/secret denylist tests。
- SDK wheel build + 在干净虚拟环境 import。
- Sim/IB contract tests 全通过。
- 数字 ID 和 UUID 的下单、取消、查询、成交匹配与事件持久化测试。
- `rg` 确认共享 DTO、Orders model/repository/service/API 不再出现 `ib_order_id/ib_perm_id/ib_open_close`；IB adapter SDK mapping 内部除外。
- `pytest` focused suites；必要时全量 `pytest`。
- mypy/type check（若项目已配置）和 compileall。

### 部署/运行说明文档

记录订单历史删除确认、关联表清理、schema 检查、watchdog 服务停启、SDK 构建/发布和本地 editable install。该阶段是破坏性部署，不能滚动部署，也不能在普通 startup 自动执行 reset。

### 完成/退出条件

- SDK 1.0 contract 稳定。
- 新 schema/API/DTO 中不存在旧 IB 专属字段或 alias。
- Sim/IB 的下单、取消、成交和 reconcile 行为回归通过。
- UUID order ID 不被截断或强转整数。
- reset 和全新安装两条路径产生相同 schema。

## 5. Phase 2：Adapter Profile Registry

### 开始前设计/修改方案与人工审核

输出 profile schema、环境变量矩阵、plugin allowlist、启动选择规则和迁移表。特别说明“Redis key 不存在”与“目标无效”两种情况；人工确认不允许无效目标自动落到 Sim。

### 阶段目标

在不改变单 active adapter 模型的前提下，使 Runner 能识别多个已安装/已配置 profile。

### 修改范围

- 新增 profile registry、configuration validator、entry point discovery。
- 新增 `BROKER_RUNNER_ENABLED_ADAPTERS`、`BROKER_RUNNER_DEFAULT_ADAPTER_ID`。
- adapter settings 按 `SIM_`、`IB_`、`ALPACA_` 命名空间隔离。
- active selection store 接口；本阶段只在启动时读取，不开放切换 API。
- manifest/profile API 泛化；修复 `PAPER == IB` 的错误推断。
- 保留 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 兼容路径和弃用告警，默认行为保持不变。

### 并行流程

可并行：

- A：Runner registry/settings/store。
- B：system info response/type 的通用化，但前端仍只显示。

两路共用同一 schema，schema 先经审核冻结。

### 验证方法

- profile 组合矩阵：Sim only、Sim+IB、无效 ID、插件缺失、配置缺失、SDK 不兼容。
- 验证无效 active ID 导致 Runner not-ready 并给明确错误，不静默 fallback。
- 旧 `.env` 只含 entrypoint 时仍按原 adapter 启动。
- manifest 不再把 Alpaca Paper 显示为 IB。

### 部署/运行说明文档

提供旧配置到 profile 配置的迁移示例、环境变量说明、ready 失败排查。该阶段部署后仍保持 feature flag 关闭和单 adapter 固定启动。

### 完成/退出条件

- 旧安装无行为变化。
- profile 列表不泄露 secret/entrypoint。
- 任意 profile 配置错误都可诊断且无 fallback。

## 6. Phase 3：统一 Adapters 仓库与 IBKR Paper 渐进迁移

> 当前状态：`DEPLOYED_AWAITING_ACCEPTANCE`。最终方案见 [phase-3-unified-adapters-repository-implementation-plan.md](phase-3-unified-adapters-repository-implementation-plan.md)。adapters commit 已固定并推送为 `d0bedef25c792ed948ecc414f30dd618e907fc03`；package/release 发布、Gateway soak、package provider 切换和真实 Paper 订单仍需单独批准。

### 开始前设计/修改方案与人工审核

输出 monorepo workspace、package 命名、依赖隔离、CI/release matrix、IB 迁移 parity、双实现观察期和旧实现删除条件。人工批准仓库、许可证和迁移顺序后开发；该批准不授权删除核心内旧 IB。

### 阶段目标

建立可持续增加 broker 的统一开源仓库，并把现有 IBKR Paper adapter 迁移成第一个独立 package，同时保持当前生产 entrypoint 不变。

### 修改范围

- 在项目根目录 `adapters/` 初始化 `git@github.com:winglight/algo-trader-broker-adapters` submodule，并在其中创建 workspace 和 `packages/ibkr-paper/`。
- 新增 `templates/adapter-package/`、`docs/adding-an-adapter.md` 和 package 命名/发布检查，为后续 adapter 固化扩展方式。
- IB package 只依赖公开 Broker SDK 和 IB client library，不依赖核心 `src.*`。
- 复制并适配现有 IB 实现，保留行为、error/event source 和 capability。
- 构建独立 IB wheel、SBOM、依赖锁定、path-based CI 和独立 release。
- 核心镜像可安装 wheel，但 `ibkr_paper` active profile 仍指向旧实现。
- 增加旧/新 IB contract parity tests；不得通过删除断言来“适配”新实现。
- 预建 `packages/alpaca-paper/` package 骨架和仓库级 entrypoint 检查，但本阶段不实现 Alpaca 业务逻辑。

### 并行流程

部分并行：

- A：workspace、CI、release 和 repository tests。
- B：IB package 迁移与公共 SDK import。
- C：核心侧新旧 IB parity harness。

先冻结目录和 package contract，再并行；切换 entrypoint 和 Paper soak 必须串行且另行审核。

### 验证方法

- 新旧 IB 对同一 fake client/fixture 的 manifest、account、order、event、market data contract 输出一致。
- 新 IB wheel 在不安装 algo-trader 源码的干净环境中可 import 并运行 SDK contract tests。
- 两个 package 的依赖树隔离检查：IB wheel 不依赖 `alpaca-py`。
- 人工批准后，在专用 IB Paper 账户执行新 package soak；核心旧实现仍可显式恢复。
- release artifact checksum/SBOM 可复现。

### 部署/运行说明文档

仓库根 README 说明新增 adapter 的目录模板、CI/release 规则；IB package README 说明配置、Gateway、测试和兼容矩阵。文档不得包含真实凭据。

### 完成/退出条件

- 发布不可变 IB package release/wheel，并记录 checksum。
- 新旧 IB parity 与 Paper soak 证据经人工验收。
- 核心内旧 IB 仍保留；删除需后续独立人工批准。

## 7. Phase 4：同仓新增 Alpaca 与 Runner Shadow 验证

> 当前状态：`LOCAL_DEVELOPMENT_COMPLETE_PENDING_REVIEW`。最终方案见 [phase-4-alpaca-paper-adapter-implementation-plan.md](phase-4-alpaca-paper-adapter-implementation-plan.md)，验证证据见 [phase-4-verification-report.md](phase-4-verification-report.md)，运行说明见 [phase-4-deployment-runbook.md](phase-4-deployment-runbook.md)。外部动作仍受独立门禁约束。

### 开始前设计/修改方案与人工审核

执行 [Phase 4 最终实施方案](phase-4-alpaca-paper-adapter-implementation-plan.md)，其中已经冻结 SDK 版本、REST/WS 对应表、状态/错误映射、rate limit、重连/去重、IEX entitlement、secret handling、核心 opt-in 构建、profile 配置和 shadow 方法。人工验收 Phase 3 并批准最终方案第 16 节后才能开发；wheel 发布、真实凭据和 Paper 操作仍有独立门禁。

### 阶段目标

在 `packages/alpaca-paper/` 实现 Alpaca Paper 美股/ETF adapter，让核心 Runner 能加载外部 wheel，但默认安装和运行仍不启用它。

### 修改范围

- 在 adapters 仓库实现 lifecycle、account、positions、stock orders、cancel/reconcile、historical data 和支持的 streams。
- futures/options/DOM/scanner 返回明确 capability errors。
- 构建 Alpaca wheel、SBOM、依赖锁定、CI 与脱敏日志测试。
- broker-runner 增加显式 opt-in image target，可从本地 checksum 已验证的 artifact 安装锁定 Alpaca wheel；默认 image target 不安装 Alpaca，IB 仍使用核心 provider。
- 添加 `alpaca_paper` registry metadata 和配置校验。
- 增加 Runner-to-adapter contract/integration test。
- Account/Orders/Market Data 做 Alpaca DTO compatibility 验证。
- 策略 capability gate 首先支持 STK/ETF vs FUTURE。

### 并行流程

可以并行：Alpaca trading/order、market data/stream、core registry/image integration 三路在 contract 冻结后并行；真实 Paper shadow 必须在集成完成后串行。

### 验证方法

- 默认 Sim/IB 启动回归。
- Alpaca wheel 在不安装核心源码的干净环境中通过 Broker SDK contract suite；Alpaca wheel 不依赖 IB client library。
- 手动设定 active Alpaca，在隔离 Paper 账户运行完整 read/order/data flow。
- futures 策略启动和 future order API 两处都被拒绝。
- 对比 Alpaca dashboard、Runner events、Orders DB 和 Account positions。
- 运行 1 个完整美股交易日的连接/stream shadow soak，记录重连与差异。

### 部署/运行说明文档

新增 Alpaca Runner 本地运行、health/ready/manifest/capabilities 检查、日志位置和凭据轮换说明。服务控制必须委托 watchdog。

### 完成/退出条件

- Alpaca 可被显式配置启动。
- 默认 active adapter 未改变。
- soak 无未解释订单/持仓差异。

## 8. Phase 5：受控 Adapter 切换后端

### 开始前设计/修改方案与人工审核

输出状态机、Redis keys/TTL、锁、authoritative preflight 查询、API/OpenAPI、权限、幂等、watchdog 调用、超时、回滚和人工恢复 runbook。必须逐条由人工确认切换 blocker，尤其是“无持仓/无挂单/无运行策略”。

### 阶段目标

提供安全、可审计、不可并发的 adapter 切换控制面。

### 修改范围

- 主 API switch orchestrator 和 profile endpoints。
- Strategy/Orders 全局 switch gate。
- Redis selection/operation/lock store。
- watchdog broker-runner restart 委托。
- readiness + manifest verification、事务回滚。
- WebSocket 状态推送和审计事件。

不实现强制切换，不实现热替换。

### 并行流程

不并行核心状态机。完成后可并行补 API contract tests 和审计展示数据，但 orchestration/lock/rollback 由单一路径实现。

### 验证方法

- 状态机 unit tests 和 Redis concurrency tests。
- blockers：运行策略、挂单、partial fill、持仓、服务不可达、配置无效、capability 不足。
- 并发 activate 仅一个成功进入 restarting。
- Sim→Alpaca→Sim、Sim→IB→Sim 的受控集成测试。
- 目标启动失败后成功回滚；再次模拟回滚失败时 gate 保持关闭。
- 验证主服务/业务服务无 Docker API/CLI 调用，只调用 watchdog HTTP action。
- 验证前端无需轮询即可收到所有终态推送。

### 部署/运行说明文档

提供 feature flag、watchdog service 配置、Redis key 说明、正常切换、失败回滚、manual intervention runbook。记录如何确认无持仓/挂单/运行策略。

### 完成/退出条件

- 所有失败路径有确定终态。
- 没有静默 Sim fallback。
- 切换期间新订单/策略启动无法穿透 gate。

## 9. Phase 6：顶部栏切换 UI

### 开始前设计/修改方案与人工审核

输出交互稿、API 类型、WebSocket event handling、toast 分类、键盘/屏幕阅读器行为和 mobile layout。人工审核 UI 后开发。

### 阶段目标

将现有不可点击 adapter badge 改为可访问的 profile selector，并准确展示后端状态。

### 修改范围

- 通用 adapter type，移除 `sim | ib` 硬编码。
- TopBar button/dropdown/confirm dialog。
- Redux/API/WebSocket state。
- switching/blocked/failed/active 状态与 toast。
- i18n、CSS、可访问性和小屏布局。

前端只展示/交互，不实现 blocker、capability 或排序业务规则。

### 并行流程

可并行：

- A：API/store/WebSocket state。
- B：TopBar 视觉与可访问性。

最终必须通过真实后端状态机联调，禁止用前端 mock 作为验收证据。

### 验证方法

- Component tests：0/1/多个可用 profiles、当前项、无效配置、切换中、blocked、rollback。
- 确认普通业务拒绝用 warning/info toast，系统异常用 error toast；默认 5 秒。
- 验证没有 interval/fetch polling。
- `./scripts/run/frontend.sh check`。
- 浏览器手工验证 desktop/mobile、键盘操作和页面可视区右上角 toast。

### 部署/运行说明文档

说明 feature flag、菜单状态含义、切换前提和常见 blocker。前端仍使用主程序既有运行方式；容器重启通过 watchdog 管理链路。

### 完成/退出条件

- UI 状态与后端 operation 一致。
- 无前端业务判定或轮询。
- 未配置 Alpaca 不可被激活且不泄露配置细节。

## 10. Phase 7：Public 多 Adapter 安装

### 开始前设计/修改方案与人工审核

输出完整 prompt transcript、非交互变量表、`.env` diff、compose profile、secret 输入/重跑行为、旧安装升级路径和失败回滚。人工必须批准安装器交互和默认值。

### 阶段目标

让 Public 安装时可同时配置 IBKR Paper 和 Alpaca Paper，并选择初始 active adapter。

### 修改范围

- `public/setup_and_run.sh` 从单选改为多 profile 配置。
- `public/.env.example`、compose、broker-runner/watchdog config。
- Alpaca secret 非回显采集、Paper endpoint 固定、IEX 默认。
- 旧 `BROKER_ADAPTER_MODE` 迁移兼容，明确 deprecation。
- 安装后只读 probe 和错误提示。
- Public README/升级/卸载/凭据轮换说明。

### 并行流程

可并行：

- A：交互安装器与 shell tests。
- B：compose/env/image pin。
- C：Public 文档。

三路使用同一环境变量规范；先冻结变量名再并行。

### 验证方法

至少覆盖安装矩阵：

- Sim only。
- Sim + IB，初始 IB/Sim。
- Sim + Alpaca，初始 Alpaca/Sim。
- Sim + IB + Alpaca，三者分别作为初始项。
- Alpaca 缺 key/secret、错误凭据、live URL 注入、空输入、重复执行安装器。
- 旧 public `.env` 升级且原 IB/Sim 行为不变。

使用 shell/lint/config tests 和隔离目录的安装 dry-run；真实 compose 验证必须遵守 watchdog 控制边界。

### 部署/运行说明文档

提供交互与非交互安装示例、Alpaca Paper key 获取、IEX 限制、初始 adapter 选择、安装后 UI 切换、secret rotation 和恢复步骤。

### 完成/退出条件

- 安装器不回显 secret。
- 多 adapter 配置不互相覆盖。
- 已配置列表与 UI 列表一致。
- 镜像含锁定且可验证的外部 wheel。

## 11. Phase 8：端到端验收与灰度启用

### 开始前设计/修改方案与人工审核

输出正式验收方案、Paper 账户、交易标的/数量、交易时段、监控阈值、故障注入、回滚负责人和证据存档位置。只有人工批准后才允许发出 Paper 订单。

### 阶段目标

证明股票/ETF 交易和 adapter 切换在真实运行链路中安全可用，再决定是否默认开放 UI 功能。

### 修改范围

- 只修复验收发现且在已批准范围内的问题。
- 完成 OpenAPI、`docs/specification.md`、Broker Runner、Public 和独立 adapter 文档。
- feature flag 灰度配置和发布说明。

### 并行流程

不并行关键 E2E。按 Sim→Alpaca→Sim 和 Sim→IB→Sim 顺序执行，避免同时改变多个 broker 状态。

### 验证方法

- Alpaca Paper：AAPL 与 SPY 的下单、取消、成交、账户/持仓/Orders DB reconcile。
- 确认 Alpaca active 时 MNQ 策略和 future order 均被显式拒绝。
- 切换前持仓/挂单 blocker、切换中 order gate、切换后订阅恢复。
- 目标启动失败与回滚故障注入。
- 至少一个完整美股交易日 soak；如需 IB 期货验证，另选人工批准的期货时段。
- 后端 focused/full tests、前端 check、Public 安装矩阵全部通过。

### 部署/运行说明文档

最终 runbook 必须包含：

- 安装与升级。
- 配置检查与凭据轮换。
- 正常切换与所有 blocker 解释。
- Alpaca IEX 数据限制与 futures 不支持说明。
- 监控/日志/审计位置。
- rollback 和 `failed_manual_intervention` 恢复。
- 所有服务重启均通过 `SERVICE_WATCHDOG_URL`，不得直接 Docker CLI。

### 完成/退出条件

- 人工签署 E2E 验收。
- 没有未解释订单、持仓或事件差异。
- 运行手册完成演练。
- feature flag 是否默认开启由人工单独决定。

## 12. 推荐 PR 切分

每个 Phase 可以再拆为小 PR，但不得跨阶段：

1. `sdk-contract-and-string-order-id`
2. `broker-profile-registry`
3. adapters 仓库：`workspace-and-ibkr-package`、`ibkr-parity-and-release`
4. adapters 仓库：`alpaca-paper-core`、`alpaca-paper-market-data`、`alpaca-paper-release`
5. core：`pin-external-adapter-packages-and-contract-tests`
6. `adapter-switch-orchestrator`、`adapter-switch-gates-events`
7. `topbar-adapter-selector`
8. `public-multi-adapter-installer`
9. `e2e-runbooks-and-feature-flag`

## 13. 风险清单与控制

| 风险 | 影响 | 控制 |
| --- | --- | --- |
| 将 Alpaca Paper 误当 futures broker | 订单无法执行或误路由 | capability 双层 gate，显式错误，无转换/fallback |
| UUID order ID 被强转整数 | 订单无法 reconcile/cancel | Phase 1 全链路 string compatibility |
| 切换时旧 broker 尚有风险敞口 | 持仓/订单失去管理 | 无策略、无挂单、无持仓硬 blocker |
| Runner restart 窗口穿透新订单 | 重复/丢失订单 | 后端全局 gate + 分布式锁 |
| 目标启动失败 | 交易服务不可用 | 显式 transactional rollback；失败则保持 gate |
| 免费 Paper 数据不完整 | 策略信号偏差 | 默认 IEX 明示，entitlement capability/错误 |
| 外部包与核心协议漂移 | 启动或字段不兼容 | SDK major 协商、锁版本/hash、contract CI |
| 同仓 packages 运行依赖互相污染 | 镜像膨胀或 broker SDK 冲突 | 每 package 独立 pyproject/wheel/依赖树，CI 做交叉依赖禁止检查 |
| 迁移 IB 时同时改变行为 | 既有 IB 交易回归 | 旧/新 parity、旧 entrypoint 保留、单独 Paper soak 和人工切换 gate |
| 安装器覆盖另一 adapter 凭据 | 已配置 adapter 不可用 | 独立 env namespace、多次执行矩阵测试 |
| secret 泄露 | 账户安全 | 非回显输入、API 脱敏、日志扫描、无前端返回 |
| 前端自行判断安全 | 与真实状态不一致 | 后端 authoritative preflight + WebSocket push |

## 14. 最终验收定义

只有同时满足以下条件，本项目才算完成：

- IBKR 与 Alpaca adapter 源码位于同一个独立开源 adapters 仓库的不同 packages；核心仓库最终无其复制实现。
- 新 adapter 可按 `packages/<adapter-id>/` 模板增加，且各 package 依赖、版本、wheel 和 release 相互独立。
- Alpaca Paper 可完成美股/ETF 的账户、行情、订单、成交和持仓闭环。
- Alpaca futures 明确不支持且在策略启动和订单提交两层阻断。
- Sim、IBKR Paper、Alpaca Paper 可按“已配置”状态在顶部栏受控切换。
- 切换具备安全预检、后端 gate、watchdog 重启、ready 验证、审计与显式回滚。
- Public 安装器能同时配置 IB 与 Alpaca，Sim 永久可用，secret 不泄露。
- 现有 Sim/IB 行为及策略/订单/行情回归测试通过。
- 每个阶段都有事前设计、人工批准记录、验证证据和部署/运行文档。
