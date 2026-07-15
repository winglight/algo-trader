# Phase 2 Adapter Profile Registry 最终实施方案

> 状态：`ACCEPTED`
> 方案日期：2026-07-15  
> 预计开发时间：5–8 个工作日  
> 部署风险：低到中；默认关闭，不改变当前 IBKR Paper 启动路径

## 1. 审核门禁与前置条件

本文件是 Phase 2 开发前必须生成并经人工审核的最终设计/修改方案。本阶段在同时满足以下条件前不得修改运行代码：

1. Phase 1 补齐 IBKR Paper “单笔精确取消成功且不影响另一笔挂单”的真实证据；
2. Phase 1 验证报告更新为 `ACCEPTED`；
3. 人工明确批准本文第 16 节的 10 项审核结论。

“继续 Phase 2”只授权生成和修订本方案，不代表绕过 Phase 1 验收，也不代表授权开发、部署或运行真实 Paper 订单。

## 2. 阶段目标

在不改变“任一时刻只有一个 active adapter”的前提下，让 Broker Runner 能识别多个已安装、已启用和已配置的 adapter profile，并在进程启动时确定唯一 active profile。

本阶段完成后：

- 现有安装默认仍按 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 启动 Sim 或 IBKR Paper；
- 显式开启 profile registry 后，可登记 `sim`、`ibkr_paper` 及未来外部插件，但只实例化一个 active profile；
- active profile 配置无效、插件缺失、SDK 不兼容或 Redis 中目标无效时 fail-closed，不自动落到 Sim；
- Runner 和主程序可返回脱敏后的 profile/manifest 信息，但不提供切换动作；
- 不接入 Alpaca、不迁移 IB 源码、不修改订单 schema、不增加前端选择器。

## 3. 当前代码基线与问题边界

当前代码的可复用边界如下：

- `src/broker_runner/settings.py` 只读取一个 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`，`adapter_settings()` 同时混合 Sim 默认值与全部 `BROKER_RUNNER_IB_*`；
- `src/broker_runner/plugin_loader.py` 可加载一个 `module:function`，并已执行 Broker SDK protocol/manifest 校验；
- `src/broker_runner/application.py` 在 `create_app()` 时立即实例化 adapter，所有路由闭包直接引用该实例；
- `/broker/manifest` 已能提供 adapter identity、environment、version 和 capability；
- `src/server/routes/system.py` 把任何 `PAPER`/`LIVE` environment 推断成 IB，未来会错误显示 Alpaca Paper；
- Phase 1 已使订单与成交使用 adapter-scoped identity，Runner 已拒绝 identity 不匹配的结果和事件。

因此本阶段只改 Runner 的启动边界、配置解析、只读 profile 投影及主程序显示投影，不改 Strategy → Risk → Orders → Broker Runner 的交易调用链。

## 4. 明确不在本阶段实施的内容

- 不增加 Alpaca SDK、凭据或业务代码；
- 不创建独立 adapters 开源仓库，也不迁移 IBKR；
- 不支持同一插件配置多个账户 profile；首版 profile ID 与 adapter ID 一一对应；
- 不提供 activate/switch API，不写 active selection，不调用 watchdog 重启；
- 不增加顶部栏 selector，不改变前端交互；
- 不做 inactive broker 的网络连接或凭据 probe；
- 不修改 `orders`、`order_fills` 或其他 MariaDB schema；
- 不加入自动 fallback、兼容别名或从未知 entrypoint 猜测 adapter 类型。

## 5. 核心设计决策

### 5.1 双模式渐进启用

新增显式开关：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
```

- `false`：完全走当前 legacy entrypoint 路径，现有 `.env` 行为不变；
- `true`：进入 registry 模式，必须同时配置 enabled/default，禁止读取任意 entrypoint 作为 active 目标；
- 开关值、列表、ID 或数值格式非法时直接报配置错误，不能使用静默默认值纠正。

Phase 2 部署时该开关保持 `false`。开启 registry 模式属于部署后的独立人工操作。

### 5.2 Profile identity

首版 profile ID 只能使用小写 ASCII：`^[a-z][a-z0-9_]{1,63}$`。内建 ID 为：

```text
sim
ibkr_paper
```

`profile_id` 是订单生命周期中的 `adapter_id`。加载后必须满足：

```text
profile.profile_id == adapter.manifest().adapter_id
```

结果、事件及 manifest 任一处不一致都拒绝启动或拒绝事件。Phase 2 不支持 `ibkr_paper_account_2` 之类同插件多 profile；这避免为了未来场景提前修改 SDK identity 传播链。

### 5.3 Profile 描述模型

内部模型 `AdapterProfileDefinition` 至少包含：

```text
profile_id
display_name
plugin_name
source_kind        # builtin | package
entrypoint         # 仅内部使用
settings_namespace
enabled
installed
configuration_status
configuration_errors
```

只读 API 模型 `AdapterProfileView` 只包含：

```text
profile_id, display_name, environment, enabled, installed,
configured, configuration_status, active, adapter_version,
protocol_version, capabilities, diagnostic_codes
```

API 不返回 `entrypoint`、环境变量名、host/account 明细、API key、secret 或原始异常。

### 5.4 插件 allowlist 与 discovery

新增固定 entry point group：

```text
algo_trader.broker_adapters
```

发现规则：

1. `sim` 与当前核心内 `ibkr_paper` 使用代码内只读 descriptor allowlist；
2. 外部 package 只能通过上述 Python entry point group 被发现；
3. entry point name 必须与 profile ID 完全一致；
4. 只有 `BROKER_RUNNER_ENABLED_ADAPTERS` 中的 ID 可成为候选；
5. 重名、重复、未知 source、manifest 不匹配或 SDK major 不兼容均标记为不可用；
6. API 和 Redis 都不能提交 `module:function`，任意 entrypoint 字符串不得成为远程代码加载入口。

Phase 2 不安装外部 wheel；discovery 只通过 fake distribution 测试为 Phase 3 固化接口。

## 6. 配置与启动选择规则

### 6.1 环境变量矩阵

| 变量 | Legacy 模式 | Registry 模式 | 规则 |
| --- | --- | --- | --- |
| `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED` | 缺失/`false` | 必须为 `true` | 只接受明确布尔值 |
| `BROKER_RUNNER_ADAPTER_ENTRYPOINT` | 当前唯一来源 | 忽略并记录一次弃用告警 | 不可由 API 修改 |
| `BROKER_RUNNER_ENABLED_ADAPTERS` | 忽略 | 必填 | 逗号分隔、去空白、禁止重复/未知 ID |
| `BROKER_RUNNER_DEFAULT_ADAPTER_ID` | 忽略 | 必填 | 必须属于 enabled 集合 |
| `BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY` | 忽略 | 可选 | 默认 `broker_runner:active_adapter_id` |
| `BROKER_RUNNER_SIM_*` | 保持现状 | 只传给 Sim | 严格类型校验 |
| `BROKER_RUNNER_IB_*` | 保持现状 | 只传给 IBKR | 严格类型/范围校验 |
| `BROKER_RUNNER_ALPACA_*` | 不读取 | 不读取 | Phase 4 才增加 |

Registry 模式的 `adapter_settings(profile_id)` 只返回该 profile 命名空间；禁止把 IB 设置传给 Sim，或反向混入。

### 6.2 Active selection store

新增只读接口：

```python
class ActiveAdapterSelectionStore(Protocol):
    async def read_active_profile_id(self) -> str | None: ...
```

Phase 2 不提供 write 方法。启动规则固定为：

1. registry 开关关闭：使用 legacy entrypoint；
2. registry 开关开启且没有 Redis 配置：使用 default ID；
3. registry 开关开启且 Redis 可用、key 不存在：使用 default ID，但本阶段不写回 key；
4. Redis key 存在且值合法：使用该 ID；
5. Redis key 存在但为空、格式非法、未 enabled、未安装或配置无效：启动失败；
6. 已配置 Redis 作为 selection store 但连接/读取失败：启动失败，不使用 default ID；
7. active adapter 的 factory、manifest 或 SDK 校验失败：启动失败，不尝试下一个 profile或 Sim。

这一区分了“从未选择过”与“存在一个错误目标”，也为后续受控切换保留稳定语义。

## 7. Runner 启动生命周期修改

当前 adapter 在 `create_app()` 中同步创建，无法先异步读取 Redis。Phase 2 按最小范围调整为：

1. `create_app()` 只构建 settings、registry 和 FastAPI；
2. lifespan 初始化 Redis 后解析 active selection；
3. resolver 校验 profile、隔离设置并创建唯一 adapter；
4. 校验 manifest/profile identity 与 SDK protocol；
5. 将 adapter 写入 `app.state.adapter`，再绑定 handler、stream manager 和启动任务；
6. 路由通过单一 `_active_adapter(request/app)` accessor 读取实例；
7. selection/registry 失败时 lifespan 启动失败，容器保持 not-ready，并输出结构化错误码；不创建占位 adapter。

这是一项机械性生命周期调整，不改变任何 adapter 方法、路由 payload 或执行顺序。legacy 模式也走同一 accessor，但仍由原 entrypoint 决定实例。

## 8. 只读 API 与主程序显示

Runner 新增：

```text
GET /broker/profiles
```

响应包含 registry mode、active profile ID 和脱敏 profile views。该接口只读，不接受 query 中的 entrypoint，不连接 inactive adapter。

现有 `/broker/manifest` 保持 SDK payload，不删除字段。主程序 `/system/info` 的 `broker_adapter` 改为直接使用 manifest：

- `kind` 使用真实 `adapter_id/profile_id`，不再把 `PAPER`/`LIVE` 推断为 IB；
- `label` 使用 manifest `display_name`；
- 增加 `environment`、`adapter_version`、`protocol_version`；
- manifest 不可达时返回 `kind=unknown` 与可诊断状态，不再读取 entrypoint 猜测成 Sim/IB。

前端本阶段只扩展响应类型并继续显示现有 badge，不增加 selector。系统信息不可达属于未知状态，不伪装成 Sim。

## 9. 修改范围与文件计划

### 9.1 新增文件

```text
src/broker_runner/profile_models.py
src/broker_runner/profile_registry.py
src/broker_runner/profile_settings.py
src/broker_runner/active_selection.py
tests/broker_runner/test_profile_registry.py
tests/broker_runner/test_profile_settings.py
tests/broker_runner/test_active_selection.py
tests/broker_runner/test_profile_api.py
docs/broker_runner/phase-2-verification-report.md
```

### 9.2 修改文件

```text
src/broker_runner/settings.py
src/broker_runner/plugin_loader.py
src/broker_runner/application.py
src/server/routes/system.py
config/broker_runner_service.env.example
tests/test_server_routes_system_notifications.py
frontend/src/services/systemApi.ts
docs/broker_runner/broker_runner_service.md
docs/specification.md
docs/broker_runner/alpaca_paper_adapter_development_plan.md
```

若实施中发现必须修改上述范围之外的交易服务、数据库 schema、watchdog、安装器或 adapter SDK，立即停止并提交方案变更，不能以“顺手重构”扩大 Phase 2。

## 10. 开发步骤

### 10.1 Step 2.0：前置验收（串行）

- 通过受控 Paper 窗口创建两笔不会成交的 IBKR Paper 订单；
- 精确取消其中一笔，确认目标消失且另一笔仍存在；
- 精确取消剩余订单，确认 open orders 和 position 均为零；
- 更新 Phase 1 报告并取得人工验收。

该步骤会触及 Paper 账户，必须另行确认运行窗口，不能因批准本文而自动执行。

### 10.2 Step 2.1：冻结模型与纯配置解析（串行）

- 实现 profile model、ID 校验、enabled/default 解析和 namespace 隔离；
- 保持 legacy settings 结果 golden test 不变；
- 冻结 API 投影后再进入并行开发。

### 10.3 Step 2.2：Registry/selection 与系统投影（可并行）

在 Step 2.1 contract 冻结后可并行：

- 流程 A：plugin discovery、allowlist、active selection store、resolver；
- 流程 B：`/system/info` 通用 manifest 投影、前端只读类型和 badge 回归；
- 流程 C：profile matrix、secret redaction、fake distribution 测试和文档。

三路不得同时修改 `profile_models.py`；模型变更必须先合并审核。

### 10.4 Step 2.3：Runner 生命周期接入（串行）

- adapter 创建移动到 lifespan；
- 所有 adapter 路由改用统一 accessor；
- legacy 和 registry 两条启动路径运行同一 contract suite；
- 验证错误目标不创建 adapter、不注册 ready 服务、不连接 broker。

### 10.5 Step 2.4：集成、部署演练与阶段验收（串行）

- feature flag 关闭部署，确认当前 IBKR Paper 行为不变；
- 在隔离测试进程中运行 registry matrix，不改变真实 active selection；
- 输出 verification report 和实施偏差；
- 等待人工验收，未验收不进入 Phase 3。

## 11. 验证方法

### 11.1 单元与 contract 测试

- legacy Sim entrypoint、legacy IBKR entrypoint golden tests；
- Sim only、Sim + IB、顺序变化和重复 ID；
- default 不在 enabled、未知 ID、非法 ID、空 ID；
- Redis key 不存在、合法、空值、未知、未 enabled；
- Redis 不可达时 fail-closed；
- plugin 缺失、重复、factory 缺失、manifest identity 不一致；
- SDK protocol major 不兼容；
- Sim/IB 设置严格隔离和错误类型/range；
- profile API secret/entrypoint/env-name denylist；
- Alpaca Paper manifest fixture 不再被主程序标记为 IB；
- manifest 不可达显示 unknown，不显示 Sim。

### 11.2 回归验证

至少执行：

```text
tests/broker_runner/
tests/test_server_routes_system_notifications.py
Phase 1 Orders/SDK focused suite
frontend lint + build
Python compileall（修改范围）
```

若全量 `pytest` 仍被 Phase 1 已记录的既有 collection error 阻断，报告必须分别列出 baseline failure 与 Phase 2 focused 结果，禁止删除断言或增加 fallback 使其“通过”。

### 11.3 运行验收矩阵

| 场景 | 期望 |
| --- | --- |
| 开关关闭 + 当前 IB entrypoint | manifest 仍为 `ibkr_paper`，行为不变 |
| 开关关闭 + Sim entrypoint | manifest 仍为 `sim` |
| 开关开启 + Sim only + key 不存在 | 启动 Sim，不写 Redis |
| 开关开启 + Sim/IB + key=`ibkr_paper` | 只实例化 IB |
| key=`alpaca_paper` 但插件未安装 | 启动失败，不连接 IB/Sim |
| key 值无效 | 启动失败，日志有稳定诊断码 |
| Redis 配置存在但不可达 | 启动失败，不使用 default |
| inactive IB 配置错误、active Sim | 列表标记 invalid；Sim 可启动 |
| active IB 配置错误 | 启动失败 |

## 12. 安全与可观测性

- 日志使用 `broker.profile_id`、`broker.registry_mode`、`broker.profile_source`、`broker.configuration_status` 和稳定 error code；
- 日志及 API 对 key、secret、password、token、authorization、完整 account 值执行 denylist；
- 外部异常只输出异常类型和脱敏摘要；
- profile API 不返回 entrypoint，防止泄露内部模块布局或形成未来注入接口；
- 不可用 inactive profile 是业务状态；active target 不可用是启动错误；两者不能混淆。

## 13. 部署与运行说明

详细命令和回退步骤见 [phase-2-deployment-runbook.md](phase-2-deployment-runbook.md)。部署原则为：

1. 通过 watchdog 委托重启 Broker Runner，禁止业务服务直接调用 Docker CLI/API；
2. 首次部署保持 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false`；
3. 验证当前 IBKR Paper manifest、account、open orders 和 connection；
4. registry 模式只在隔离测试配置中开启；
5. Phase 2 不写 Redis active key、不切换真实 adapter、不重启其他交易服务；
6. 失败时关闭 registry flag 并通过 watchdog 恢复 legacy 路径，不修改订单数据。

## 14. 回滚与失败处理

本阶段无数据库变更，代码回滚不迁移数据。回滚顺序：

1. 确认无策略切换、挂单操作或部署操作正在进行；
2. 设置 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false`；
3. 保留部署前 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；
4. 通过 watchdog 重启 Broker Runner；
5. 核对 manifest identity 与部署前一致；
6. 若 legacy 路径也失败，停止并排查，禁止自动启动 Sim。

legacy entrypoint 是本阶段明确保留的兼容路径，不是运行失败时自动触发的 fallback。切换到该路径必须由配置变更和人工操作完成。

## 15. 阶段完成/退出条件

- Phase 1 已验收；
- legacy Sim/IB 启动和交易 contract 无行为变化；
- registry 模式可识别多个 profile，但只实例化 active profile；
- active selection 的缺失、无效和 store 故障语义全部有测试；
- 无效 active target 不能回落到 Sim；
- profile 列表和日志不泄露 secret、entrypoint 或账户明细；
- 主程序不再使用 `PAPER == IB` 推断；
- 默认部署 flag 关闭且当前 IBKR Paper ready；
- focused 后端测试、前端 check 和运行矩阵有证据；
- verification report、运行文档和 `docs/specification.md` 完成；
- 人工验收通过后才可生成 Phase 3 最终实施方案。

## 16. 本阶段人工审核结论

批准 Phase 2 前，需要同时确认以下 10 项：

1. 接受 Phase 2 仅实现 registry 和启动时选择，不实现运行时切换、UI、安装器或 Alpaca。
2. 接受默认 feature flag 关闭，当前 legacy entrypoint 行为保持不变。
3. 接受 registry 模式中 profile ID 与订单 `adapter_id` 一致，首版一类 adapter 只允许一个 profile。
4. 接受 Redis key 不存在时使用 default，但 key 存在且无效时启动失败。
5. 接受已配置 Redis selection store 不可达时启动失败，不回退到 default 或 Sim。
6. 接受 registry 模式忽略 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`，只加载 allowlist/标准 entry point group 中的 enabled ID。
7. 接受 inactive profile 只做本地配置校验，本阶段不连接 inactive broker 做凭据 probe。
8. 接受 `/broker/profiles` 只返回脱敏只读投影，不返回 secret、entrypoint 或配置值。
9. 接受主程序 manifest 不可达时显示 unknown，不从 env/entrypoint 猜测 Sim 或 IB。
10. 确认 Phase 1 精确取消证据和最终验收仍是 Phase 2 开发的独立前置门禁。

批准措辞必须明确，例如：

```text
批准 Phase 2 开发，并确认 Phase 2 最终实施方案第 16 节的 10 项审核结论；Phase 2 代码仅在 Phase 1 最终验收后开始。
```

审批记录：用户已明确回复“批准 Phase 2 开发，并确认 Phase 2 最终实施方案第 16 节的 10 项审核结论；Phase 2 代码仅在 Phase 1 最终验收后开始。”随后明确回复“验收 Phase 1，通过并开始 Phase 2 开发。”Phase 2 前置门禁已满足。代码、自动化验证和默认关闭部署已完成；Docker Desktop 端口转发已恢复，部署期间发现的 Cloud watchdog 与 Orders 历史成交 replay 缺陷也已修复并完成在线复现，证据见 [phase-2-verification-report.md](phase-2-verification-report.md)。用户于 2026-07-15 明确回复“Phase 2 验收通过，开发phase3”，Phase 2 状态更新为 `ACCEPTED`。
