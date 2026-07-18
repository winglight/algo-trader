# Strategy Studio Upgrade3 详细设计方案与开发计划

## 1. 文档目标

本文基于 [docs/strategy_studio/strategy_studio_upgrade3.md](/Users/chenyu/work/opensource/algo-trader/docs/strategy_studio/strategy_studio_upgrade3.md) 补充一份可直接执行的详细方案，重点解决以下硬约束：

1. `Strategy Studio` 必须可以独立运行。
2. 当 `Studio` 仅部署在云端时，不依赖本地 `api / strategy / risk / orders / market_data` 服务。
3. 当本地交易系统独立运行时，不依赖本地部署 `Studio`，只需要支持导入 `Studio` 导出的 `SPEC V2` 即可运行。
4. `Studio` 前端目录固定为 `frontend-studio`，并采用与主程序前端一致的技术架构。
5. 本轮不兼容旧数据、不导入旧工作台数据、不做灰度或滚动发布，允许全新安装、全新上线。
6. 当前未实现多用户时，系统固定使用默认用户 `guest` 与默认 workflow context `workflow-context`。

本文不再沿用“Studio 本地工作台必须和主程序同机部署”的旧思路，而是将体系明确拆成两个自治域：

- `Studio Cloud Domain`
- `Runtime Local Domain`

二者唯一强耦合物为 `Strategy SPEC V2 Package` 及其导入/导出契约。

---

## 2. 核心结论

### 2.1 目标架构

`Strategy Studio` 不应再被设计为本地交易系统的一个 UI 附件，而应被设计为：

- 一个独立的策略设计、编译、预览、仿真、发布平台。
- 一个可以在云端单独部署和运维的产品。
- 一个只通过 `SPEC V2` 产物与本地交易运行时交互的上游系统。

本地交易系统不再依赖 `Studio` 提供实时工作流执行、在线节点推理或页面级绑定；本地只需要：

- 导入 `SPEC V2`；
- 检查云端是否有新版本；
- 手动下载并更新到指定版本；
- 校验兼容性；
- 创建 deployment；
- 在 `strategy-spec-service` / `strategy_service` 中运行。

### 2.2 必须落地的解耦原则

1. `Studio` 不直接调用本地 `orders/risk/strategy` 服务。
2. `Studio` 不通过 Redis 直接向本地系统发布运行中信号。
3. `Studio` 输出物必须是可签名、可追踪、可导入的不可变版本包。
4. 本地系统运行 `SPEC` 时，不要求能回连 `Studio` 查询任何配置。
5. 本地系统允许在“用户手动检查新版本”时访问云端 `Studio API`，但运行态不依赖云端在线。
6. `SPEC` 导入后，本地必须可在离线条件下完成部署、运行、审计和版本切换。
7. 不允许用 fallback 掩盖依赖缺失；若 `Studio` 缺少云端行情/仿真能力，则对应功能直接不可用并返回明确错误。

---

## 2.3 云端市场数据方案评估

当 `Studio` 运行在云端、且只需要用于 `SPEC` 的测试运行、preview、simulation 时，当前存在两种可行方案：

1. 云端部署一套独立 `market_data` 服务。
2. 云端直接读取已同步上来的 `data/` 目录中的 parquet 历史数据。

### 2.3.1 方案 A：云端独立 `market_data` 服务

优点：

- 与本地运行时的数据契约最一致，后续更容易复用 `DataSubscriptionSpec`。
- 可以自然支持更多 symbol、更多 timeframe、更多 stream。
- 后续若要做更接近实盘的 preview / replay，更容易扩展。

缺点：

- 部署和运维成本更高。
- 需要额外处理云端数据源接入、缓存、索引、权限和可用性。
- 对当前“只支持少数 symbol 做 SPEC 测试”的阶段目标来说偏重。

适用条件：

- 云端 `Studio` 很快就要支持大量 symbol、多数据流、接近实时 preview。
- 希望云端和本地运行时尽量共享同一套 market adapter。

### 2.3.2 方案 B：云端直接读取 parquet

优点：

- 架构更简单，启动更快。
- 很适合当前“只支持 `SPY / MNQ / NVDA` 等 2-3 个 symbol”的目标。
- 不需要先把云端 `market_data` 服务完整产品化。
- 对 simulation / preview 这类以历史回放为主的能力更直接。

缺点：

- 更适合历史数据驱动，不适合扩展为通用实时行情服务。
- 需要在 `Studio` 内自己处理 parquet 索引、时间范围查询、数据完整性校验。
- 与本地 `market_data` 的接口形态不同，后续若演进到实时能力，需要再补一层适配。

适用条件：

- 云端 `Studio` 主要做 compile、preview、historical simulation。
- 短期 symbol 范围有限，且数据由外部流程定期同步到云端。

### 2.3.3 结论

当前阶段更合理的方案是：

- `Phase 1-3` 采用“云端直接读取 parquet”作为 `Studio` 的主数据方案。
- 仅支持少量白名单 symbol，例如 `SPY / MNQ / NVDA`。
- 数据范围以 `BARS` 为主，优先覆盖 `preview / simulation / parameter sweep`。

原因：

1. 这更符合当前 `Studio` 的职责，它是 `SPEC` 设计与测试平台，不是新的全量行情平台。
2. 目标是先让云端 `Studio` 独立可用，而不是先复制一套完整 `market_data` 微服务体系到云端。
3. 对本轮范围来说，历史 parquet 足够支撑 preview/simulation，复杂度最低。

### 2.3.4 后续演进建议

若后续云端 `Studio` 需要支持以下能力，再引入云端独立 `market_data` 服务更合理：

- 大量 symbol
- 更丰富的 `ticker/dom/news/options` 流
- 准实时 preview
- 多租户并发 simulation

因此建议路线是：

- 现在：`Parquet-first`
- 后续：在 `Studio` 内抽象 `market_data_adapter`，必要时替换为独立服务

---

## 3. 系统拆分

## 3.0 对象关系修正

需要明确修正当前实现和旧文档中的错误建模：

1. `workflow context` 不是 `workflow` 的一对一容器。
2. 正确关系是：`User -> Workflows -> Workflows / Presets -> Package / PackageVersion`。
3. 每个用户只有自己的一个 `workflow context`。
4. 用户在该 workflow context 中可以创建、修改、导入多个 `workflow` 和多个 `preset`。
5. 最终稳定输出物是 `Strategy SPEC package`，而不是 `workflow context` 本身。

当前单用户阶段的实际运行模型：

- `tenant_id = public-cloud`
- `user_id = guest`
- `context_id = workflow-context`

未来 SaaS 化时，只是将这个默认上下文替换为真实用户上下文，不改变对象层级。

## 3.1 Studio Cloud Domain

职责：

- Package/Version 管理
- Graph 编辑
- Schema 校验
- 编译与 canonicalization
- Preview / Simulation
- Preset / Template 管理
- Release / Export
- 团队协作、审计、资产管理
- 用户上下文消费（但不自行做主认证）

不承担：

- 本地下单
- 本地风控执行
- 本地订单状态跟踪
- 本地真实账户生命周期管理

### 3.1.1 云端最小依赖

云端独立版 `Studio` 允许依赖以下能力，但这些能力都必须封装在 `Studio Cloud Domain` 内：

- 云端数据库
- 云端对象存储
- 云端 LLM 网关
- 云端市场数据适配器
- 云端仿真引擎

换句话说，云端 `Studio` 可以依赖“自己域内的服务”，但不能依赖“本地交易主系统服务”。

当前推荐实现：

- 默认采用 `parquet_market_data_adapter`
- 从云端同步后的 parquet 数据集中读取历史 bars
- 仅对白名单 symbol/timeframe 开放 preview/simulation

## 3.2 Runtime Local Domain

职责：

- 导入 `SPEC V2 Package`
- 校验本地运行兼容性
- 创建 deployment
- 绑定本地账户/行情/risk/orders
- 执行 paper runtime
- 保存运行事件、订单归因、绩效数据

不承担：

- Package 图形编辑
- Prompt 管理
- 节点编译交互式调试
- 参数扫面 UI
- 云端版本协作

## 3.3 前端信息架构约束

云端 `Studio` 前端不得长期把不同层级对象平铺为同层面板。推荐逐级导航：

1. `Workflows Home`
2. `Workflow List`
3. `Workflow Detail`
4. `Node Detail / Preset Detail / Package Detail / Run Detail`

也就是说：

- `workflow context` 是顶层容器
- `workflow / preset / package` 是二级资源
- `node / artifact / run event` 是三级详情

`market` 当前不实现正式市场产品页，主体先放在 `preset catalog`，方便用户通过 preset 反复生成 workflow / package。

### 3.2.1 本地最小依赖

本地运行域只依赖：

- `strategy-spec-service`
- `market_data`
- `risk_service`
- `orders`
- `account`
- 主程序网关

本地不要求部署：

- `strategy_studio_service`
- Studio 前端
- 云端 preset/template 服务

### 3.2.2 本地更新职责

`strategy-spec-service` 除了导入云端导出的 `SPEC Bundle`，还必须提供：

- 查询本地已安装 package/version
- 手动检查云端是否有更新版本
- 获取某个 package 的可更新版本列表
- 手动下载并安装指定版本
- 保留本地已安装版本，允许用户自行切换 active deployment 所使用的版本

这组能力属于“版本分发与安装管理”，不是运行态强依赖。

也就是说：

- 运行中的 deployment 不要求云端在线
- 只有用户主动执行“检查更新/安装更新”时，才访问云端接口

---

## 4. 目标拓扑

```text
Cloud
  studio-web
    -> studio-api
    -> studio-db
    -> studio-object-store
    -> studio-llm-gateway
    -> parquet-market-data-adapter
    -> studio-simulation-engine

  export artifact:
    strategy package bundle (.zip / .json)

Local
  frontend
    -> api gateway
       -> strategy-spec-service
       -> strategy_service
       -> risk_service
       -> orders
       -> market_data
       -> account

  import path:
    upload SPEC bundle
      -> validate
      -> install package/version
      -> deploy
      -> run
```

---

## 5. 统一产物模型

## 5.1 产物层级

云端与本地之间唯一正式交换物定义为 `Strategy Package Bundle`。

Bundle 至少包含：

1. `package_manifest.json`
2. `normalized_spec.json`
3. `compiled_spec.json`
4. `ui_layout.json`
5. `compile_diagnostics.json`
6. `simulation_summary.json`
7. `release_metadata.json`

### 5.1.1 package_manifest.json

职责：

- 表示用户编辑态版本
- 保留名称、标签、说明、布局、节点配置、runtime specs

### 5.1.2 normalized_spec.json

职责：

- 经过 canonicalization 的稳定 JSON
- 用于 diff、hash、签名、导入兼容性判断

### 5.1.3 compiled_spec.json

职责：

- 本地运行时真正消费的版本
- 已完成 graph flatten、binding resolution、capability resolution

### 5.1.4 release_metadata.json

建议字段：

```json
{
  "bundleVersion": "1.0",
  "schemaVersion": "spec.v2",
  "packageKey": "pkg_xxx",
  "versionLabel": "v12",
  "specHash": "sha256...",
  "compilerVersion": "0.1.0",
  "exportedAt": "2026-05-13T00:00:00Z",
  "exportedBy": "user@example.com",
  "signature": {
    "algorithm": "HMAC-SHA256",
    "keyId": "studio-default",
    "value": "..."
  }
}
```

---

## 6. 后端总体设计

## 6.1 云端后端：Studio API

建议保留独立服务边界，但不要复用当前“依赖主程序代理”的工作模式。云端版可演进为：

```text
cloud/backend/src/strategy_studio_service/
  application.py
  api.py
  config.py
  schemas.py
  repository.py

  package/
  compiler/
  preview/
  simulation/
  artifact/
  preset/
  runtime_catalog/
  market_data_adapter/
  audit/
```

### 6.1.1 模块职责

- `package/`
  - workflow context、package、version、draft 管理
- `compiler/`
  - validate、canonicalize、graph compile、diagnostics
- `preview/`
  - 单次 preview run、节点 debug run、artifact 生成
- `simulation/`
  - 历史回放、参数扫描、指标计算
- `artifact/`
  - bundle 打包、签名、下载、导入清单生成
- `preset/`
  - 模板、节点预设、团队共享 preset
- `runtime_catalog/`
  - 存放本地 runtime 能力矩阵，用于导出前兼容性检查
- `market_data_adapter/`
  - parquet 索引、范围读取、symbol 白名单、时间框架映射
- `audit/`
  - 操作、编译、发布、仿真审计

## 6.2 本地后端：Strategy Spec Runtime

建议新建并明确以 `strategy-spec-service` 为唯一入口，不让 `strategy_service` 直接承担 package 管理职责。

```text
src/strategy_spec_service/
  application.py
  api.py
  config.py
  schemas.py
  repository.py

  importing/
  compiler/
  deployment/
  runtime/
  performance/
  events/
  adapters/
```

### 6.2.1 模块职责

- `importing/`
  - bundle 解包、签名校验、schema 校验、兼容性检查
- `compiler/`
  - 本地二次验证，不负责 Studio 交互式编译
- `deployment/`
  - package version -> deployment
- `runtime/`
  - 订阅行情、运行 signalGraph、生成 trade plan / order intent
- `performance/`
  - position group、PnL、deployment 绩效聚合
- `events/`
  - runtime event 记录与查询
- `adapters/`
  - market_data / risk / orders / account 客户端

---

## 7. 后端数据模型设计

## 7.1 云端数据表

在 `upgrade3.md` 既有表基础上新增多租户与导出字段。

### 7.1.1 strategy_packages

新增建议字段：

- `tenant_id`
- `context_id`
- `visibility`
- `default_runtime_profile_id`

### 7.1.2 strategy_package_versions

新增建议字段：

- `export_status`
- `artifact_bundle_uri`
- `bundle_hash`
- `signature_json`
- `compatibility_matrix_json`
- `release_notes`
- `published_at`

### 7.1.3 strategy_release_channels

用途：

- 管理 `draft / published / archived`
- 记录“某个版本是否已形成可导出正式产物”

建议字段：

- `channel_name`
- `version_id`
- `status`

### 7.1.4 studio_runtime_profiles

用途：

- 描述“本地运行环境能力矩阵”
- 让 Studio 导出前知道某个 SPEC 是否可被某类本地部署消费

示例字段：

- `profile_key`
- `runtime_family`
- `runtime_version`
- `supported_node_types_json`
- `supported_order_modes_json`
- `supported_risk_spec_types_json`
- `supported_market_streams_json`

## 7.2 本地数据表

沿用 `upgrade3.md` 中：

- `strategy_packages`
- `strategy_package_versions`
- `strategy_deployments`
- `strategy_simulation_runs`
- `strategy_simulation_artifacts`
- `spec_runtime_events`
- `position_groups`

但本地版本建议补充以下字段。

### 7.2.1 strategy_package_versions

新增：

- `import_source`
- `import_bundle_hash`
- `imported_at`
- `imported_by`
- `studio_release_metadata_json`
- `remote_package_key`
- `remote_version_label`
- `remote_published_at`
- `update_channel`
- `installed_from_release_uri`

### 7.2.2 strategy_deployments

新增：

- `runtime_profile_key`
- `compatibility_snapshot_json`
- `deployment_validation_json`

### 7.2.3 spec_runtime_events

新增：

- `event_scope`
- `trace_type`
- `trace_id`

这样可以统一表示：

- compile
- import
- update_check
- update_install
- deploy
- runtime
- order
- performance

---

## 8. 前端设计

## 8.1 云端 Studio 前端

前端应被重构为独立产品，而不是挂在本地主程序左侧菜单里的一个页面。

目录固定为：

- `frontend-studio`

技术架构要求：

- 与主程序前端保持同构技术栈
- React + TypeScript
- 与主前端一致的构建工具、lint、测试、模块组织和 UI 基础设施
- 共享可复用的 API/组件设计习惯，但不要求与 `frontend/` 强耦合打包

建议目录：

```text
cloud/frontend-studio/
  src/
  public/
  package.json
  tsconfig.json
  vite.config.ts
```

建议信息架构：

1. `Package Library`
2. `Package Designer`
3. `Compile & Diagnostics`
4. `Preview`
5. `Simulation`
6. `Release`
7. `Artifacts`
8. `Runtime Compatibility`

### 8.1.1 Package Library

能力：

- 新建 package
- 查看版本历史
- 比较版本差异
- 克隆 package
- 按标签、作者、状态筛选

### 8.1.2 Package Designer

能力：

- graph 编辑
- metadata/workflow/universe/runtime specs 编辑
- ui layout 保存
- preset 应用
- 节点参数 JSON 编辑

### 8.1.3 Compile & Diagnostics

能力：

- validate
- compile
- 展示 diagnostics
- 展示 normalized spec diff
- 展示 runtime compatibility 预检查

### 8.1.4 Preview

能力：

- 节点级 debug run
- graph preview run
- artifact 预览
- data context / node output / execution log 查看

### 8.1.5 Simulation

能力：

- profile 选择
- historical replay
- parameter sweep
- metrics / equity curve / trade list / acceptance rules

### 8.1.6 Release

能力：

- 发布正式 version
- 生成 export bundle
- 展示签名、hash、兼容矩阵
- 展示 release notes
- 提供“供本地更新检查使用”的 release feed

### 8.1.7 Runtime Compatibility

能力：

- 选择目标本地 runtime profile
- 展示不兼容节点、数据流、order mode、risk spec
- 阻止导出不兼容版本

## 8.2 本地前端

本地主系统前端不再承担 Studio 图形编辑器，只保留导入和运行管理能力。

建议新增最小页面：

1. `SPEC Packages`
2. `Deployment Manager`
3. `Runtime Events`
4. `Performance`

### 8.2.1 SPEC Packages

能力：

- 上传 `.zip/.json` bundle
- 查看 import diagnostics
- 查看 version 摘要
- 对比已安装版本
- 手动检查更新
- 查看云端最新版本与本地已安装版本差异
- 手动安装指定更新版本

### 8.2.2 Deployment Manager

能力：

- 选择 package version
- 绑定账户、symbol override、runtime override
- 创建/启动/停止 deployment

### 8.2.3 Runtime Events

能力：

- 查看 deployment heartbeat
- 查看 signal/order/risk/performance 事件

### 8.2.4 Performance

能力：

- package / version / deployment / position_group 维度绩效

---

## 9. 云端后端接口设计

## 9.1 Package / Version

建议接口：

- `POST /studio/packages`
- `GET /studio/packages`
- `GET /studio/packages/{package_id}`
- `POST /studio/packages/{package_id}/versions`
- `GET /studio/packages/{package_id}/versions`
- `GET /studio/versions/{version_id}`

## 9.2 Compile

- `POST /studio/versions/{version_id}/validate`
- `POST /studio/versions/{version_id}/compile`
- `GET /studio/versions/{version_id}/diagnostics`

## 9.3 Preview

- `POST /studio/versions/{version_id}/preview-runs`
- `GET /studio/preview-runs/{run_id}`
- `GET /studio/preview-runs/{run_id}/artifacts`

## 9.4 Simulation

- `POST /studio/versions/{version_id}/simulation-runs`
- `GET /studio/simulation-runs/{run_id}`
- `GET /studio/simulation-runs/{run_id}/artifacts`

## 9.5 Release / Export

- `POST /studio/versions/{version_id}/publish`
- `POST /studio/versions/{version_id}/export`
- `GET /studio/exports/{export_id}`
- `GET /studio/exports/{export_id}/download`

### 9.5.1 Cloud Release Feed

云端还必须提供给本地 `strategy-spec-service` 使用的版本查询接口：

- `GET /studio/releases/packages`
- `GET /studio/releases/packages/{package_key}`
- `GET /studio/releases/packages/{package_key}/versions`
- `GET /studio/releases/packages/{package_key}/versions/latest`
- `GET /studio/releases/packages/{package_key}/versions/{version_label}`

用途：

- 查询某个 package 是否存在新版本
- 返回最新正式版本的摘要、发布时间、hash、release notes、下载地址
- 支持本地仅在用户手动触发时执行 update check

## 9.6 Compatibility

- `POST /studio/versions/{version_id}/compatibility-check`

请求：

```json
{
  "runtimeProfileKey": "local-spec-runtime-0.1"
}
```

---

## 10. 本地后端接口设计

## 10.1 Import

- `POST /spec/packages/import`
- `GET /spec/packages`
- `GET /spec/packages/{package_id}`
- `GET /spec/versions/{version_id}`

`POST /spec/packages/import` 支持：

- 文件上传
- 纯 JSON body 导入
- hash 校验
- 签名校验

## 10.1.1 Update Check / Manual Update

- `POST /spec/packages/check-updates`
- `GET /spec/packages/{package_id}/updates`
- `POST /spec/packages/{package_id}/install-update`

请求与行为建议：

`POST /spec/packages/check-updates`

```json
{
  "packageIds": [101, 102],
  "cloudBaseUrl": "https://studio.example.com",
  "channel": "stable"
}
```

返回：

- 本地已安装版本
- 云端最新正式版本
- 是否存在更新
- update summary

`POST /spec/packages/{package_id}/install-update`

```json
{
  "targetVersionLabel": "v12",
  "cloudBaseUrl": "https://studio.example.com",
  "channel": "stable"
}
```

行为要求：

1. 本地手动触发后，从云端 release feed 获取目标版本元数据。
2. 下载对应 bundle。
3. 执行与普通 import 相同的 hash / signature / compatibility 校验。
4. 安装成功后登记为新的本地 package version。
5. 不自动替换正在运行的 deployment；是否切换 deployment 由用户再手动操作。

## 10.2 Deploy

- `POST /spec/deployments`
- `GET /spec/deployments`
- `GET /spec/deployments/{deployment_id}`
- `POST /spec/deployments/{deployment_id}/start`
- `POST /spec/deployments/{deployment_id}/stop`

## 10.3 Runtime

- `GET /spec/runtime/events`
- `GET /spec/runtime/summary`
- `GET /spec/performance/summary`

## 10.4 主程序网关

主程序新增聚合代理：

- `/spec/packages/*`
- `/spec/deployments/*`
- `/spec/runtime/*`
- `/spec/performance/*`

这里代理的是本地 `strategy-spec-service`，不是云端 `Studio API`。

---

## 11. 运行时兼容性设计

为保证“Studio 云端独立运行、本地无需 Studio 也能运行”，必须引入显式兼容矩阵。

## 11.1 Runtime Profile

定义：

`Runtime Profile` 表示一类本地运行环境对 `SPEC V2` 的支持能力集合。

示例：

```json
{
  "profileKey": "local-spec-runtime-0.1",
  "runtimeFamily": "algo-trader-local",
  "runtimeVersion": "0.1.0",
  "supported": {
    "nodeTypes": ["DataInputNode", "FeatureNode", "EntrySignalNode", "TradePlanNode"],
    "orderModes": ["DIRECT_LIMIT"],
    "riskSpecTypes": ["NON_OPTION_RISK_SPEC"],
    "eeSpecTypes": ["NON_OPTION_EE_SPEC"],
    "streams": ["BARS", "TICKER"]
  }
}
```

## 11.2 导出前检查

Studio 在发布导出前必须执行：

1. Schema 校验
2. Graph 校验
3. Capability 校验
4. Runtime compatibility 校验

任一步失败，禁止生成正式 bundle。

## 11.3 导入时检查

本地导入时必须再次检查：

1. bundle hash
2. schema version
3. compiler version compatibility
4. runtime profile compatibility
5. required subscriptions / order mode / risk spec support

若不兼容，直接拒绝导入或拒绝部署，不允许 silent downgrade。

---

## 12. 数据与迁移策略

本轮明确采用“新装上线”策略：

1. 不兼容旧 `Strategy Studio` workflow context 数据。
2. 不导入旧 workflow 记录。
3. 不兼容旧 V1 页面状态。
4. 不做旧表结构向新表结构的自动迁移适配层。

允许的做法：

- 新建数据表
- 新建服务配置
- 新建前端目录 `frontend-studio`
- 新建独立部署入口

不允许的做法：

- 为兼容旧工作台而在 V2 schema 中保留历史字段
- 为兼容旧接口而继续维护旧的 workflow publish 路径
- 为保留旧页面状态而引入双写或临时映射层

---

## 13. 与现有仓库代码的映射

## 13.1 可复用部分

当前可作为种子的内容：

- `cloud/backend/src/strategy_studio_service/schemas.py`
- `cloud/backend/src/strategy_studio_service/service.py` 中的 graph/spec 生成经验
- `packages/ati-shared-sdk/src/ati_shared_sdk/common.schemas` 中已有 `StrategySpecDocument` 相关对象
- `frontend/src/pages/StrategyStudioPage.tsx` 的图编辑交互原型

## 13.2 必须拆分/调整部分

### 13.2.1 当前 `strategy_studio_service` 的问题

当前实现仍然存在这些不符合目标的问题：

1. 默认挂在本地主程序代理后面。
2. 页面模型仍偏“本地工作台”。
3. 部分运行逻辑与主程序策略中心耦合。
4. 本地前端仍承载过多 Studio 交互能力。

### 13.2.2 必须调整方向

1. 保留现有 `strategy_studio_service` 作为云端版种子。
2. 新建 `strategy_spec_service` 作为本地导入与运行入口。
3. 本地前端从“编辑器”收缩为“导入 + 部署 + 运行查看”。
4. Studio 导出的 bundle 成为唯一跨域交付物。

---

## 14. 开发计划

原则：

1. 每一阶段完成后都必须可独立运行。
2. 每一阶段完成后都必须有明确验证路径。
3. 不并发推进多个高耦合大模块。
4. 不以 stub/fallback 假装完成闭环。

## 14.1 Phase 0：统一契约与目录骨架

目标：

- 固化云端域/本地域边界
- 落地 bundle 契约
- 创建 `strategy_spec_service` 目录和最小应用骨架

开发项：

1. 在 `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas` 中补全：
   - `StrategyPackageBundle`
   - `ReleaseMetadata`
   - `RuntimeProfile`
   - `CompatibilityReport`
2. 新建 `src/strategy_spec_service/*` 最小 FastAPI 应用。
3. 新增 `config/strategy_spec_service.env.example` 与 env 生成脚本。
4. 新建 `cloud/frontend-studio/` 目录骨架，并对齐主前端技术栈。
5. 定义云端 parquet 数据目录契约、symbol 白名单和最小 timeframe 支持矩阵。
6. 文档更新：
   - `docs/specification.md`
   - 本文档

完成标准：

- `strategy_spec_service` 可启动。
- `GET /healthz`
- `GET /readyz`
- `GET /service-info`

验证步骤：

1. `./scripts/run/backend.sh strategy_spec`
2. `GET http://127.0.0.1:<port>/healthz`
3. `GET http://127.0.0.1:<port>/service-info`

## 14.2 Phase 1：云端 Studio Package/Version/Compile 基线

目标：

- 将现有 Studio 从 workflow 工作台提升为 package designer 的第一版
- 完成 package/version/save/validate/compile 流程

开发项：

1. `strategy_studio_service` 新增 package/version 模型。
2. 新增 compile diagnostics、normalized spec、spec hash。
3. 前端新增：
   - Package Library
   - Version Detail
   - Compile 面板
4. `frontend-studio` 接入独立登录、路由、页面框架。
5. 去除“必须绑定本地 strategy 实例才可继续”的旧交互假设。

完成标准：

- 云端 Studio 可独立创建 package/version。
- 可在无本地服务情况下完成 validate/compile。

验证步骤：

1. 单独启动 `strategy_studio_service`
2. 打开云端/独立前端页面
3. 创建 package
4. 保存 version
5. 执行 validate/compile
6. 页面看到 diagnostics 和 spec hash

## 14.3 Phase 2：云端 Preview / Simulation 独立运行

目标：

- 云端 Studio 自己完成 preview 和 simulation
- 不依赖本地 `strategy_service / orders / risk`

开发项：

1. `preview_runner`
2. `simulation_runner`
3. 参数扫面与 metrics 计算
4. artifact 存储
5. `parquet_market_data_adapter`
6. 前端新增 Preview/Simulation 视图

完成标准：

- 云端可用 parquet 数据适配器完成 preview。
- 可生成 simulation run 和 artifacts。

验证步骤：

1. 提交一个已 compile 的 package version
2. 发起 preview run
3. 查看 node outputs / artifact
4. 发起 simulation run
5. 查看 metrics / trade list / best parameter set

## 14.4 Phase 3：Export Bundle 与兼容矩阵

目标：

- 云端生成正式导出包
- 本地具备导入前置校验所需元数据

开发项：

1. bundle 打包器
2. release metadata / signature
3. runtime profile registry
4. compatibility check API
5. cloud release feed API
6. 前端 Release / Compatibility 页面

完成标准：

- 可导出 bundle 文件。
- 导出前能阻止不兼容本地 runtime 的版本。
- 云端可返回“最新正式版本”与下载元数据，供本地手动检查更新使用。

验证步骤：

1. 选择 runtime profile
2. 执行 compatibility check
3. 发布版本
4. 下载 bundle
5. 调用 release feed 查询 latest version
6. 校验 bundle 内容包含 manifest/compiled/release metadata

## 14.5 Phase 4：本地 Import / Install / Package Registry

目标：

- 本地无需 Studio 即可安装云端导出包

开发项：

1. `POST /spec/packages/import`
2. 本地包仓库与 version registry
3. 导入 diagnostics
4. check-updates / install-update API
5. 主程序代理接口
6. 本地前端 `SPEC Packages` 页面

完成标准：

- 本地能导入 bundle。
- 导入后可查询 package/version。
- 本地能手动检查某个 package 是否有新版本。
- 本地能手动安装指定更新版本，但不自动切换运行中 deployment。

验证步骤：

1. 启动本地 `strategy_spec_service`
2. 上传 bundle
3. 查看导入结果
4. `GET /spec/packages`
5. 触发 `check-updates`
6. 触发 `install-update`
7. `GET /spec/versions/{id}`

## 14.6 Phase 5：本地 Deployment / Runtime 集成

目标：

- bundle 导入后能在本地创建 deployment 并运行

开发项：

1. deployment controller
2. subscription manager
3. signal graph runner
4. trade plan / order intent builder
5. risk/orders/account adapters

完成标准：

- 本地 deployment 可启动/停止。
- 运行时对象和 heartbeat 可见。

验证步骤：

1. 导入 bundle
2. 创建 deployment
3. 启动 deployment
4. 查看 runtime summary
5. 查看 event stream

## 14.7 Phase 6：订单归因与绩效闭环

目标：

- 本地完整支持 package/version/deployment/position_group 归因

开发项：

1. `orders` 表扩展
2. `position_groups`
3. `spec_runtime_events`
4. `performance` 聚合接口
5. 前端绩效页

完成标准：

- 下单记录可追踪到 package/version/deployment。
- 绩效可按 deployment / position_group 查询。

验证步骤：

1. 运行 deployment 产生订单
2. 查询 orders attribution 字段
3. 查询 position group
4. 查询 performance summary

## 15. 每阶段的运行与验证要求

所有阶段统一遵守以下要求：

1. 新服务必须提供 `healthz/readyz/service-info`。
2. 必须补独立 env 模板、启动脚本、服务注册。
3. 必须更新 `docs/specification.md` 中的跨模块规格。
4. 前端改动完成后必须保证页面在目标模式下独立可打开：
   - 云端 Studio 模式
   - 本地 Runtime 模式
5. 验证文档必须写出具体接口和页面检查点，不能只写“手工测试”。

---

## 16. 风险与决策

## 15.1 最大风险

最大风险不是 schema 本身，而是把云端设计器和本地运行时继续混成一个服务，最终导致：

- 云端无法独立部署
- 本地仍然依赖 Studio
- 编译态和运行态职责混乱

### 决策

必须将“设计态服务”和“运行态服务”拆为两个产品边界：

- `strategy_studio_service`
- `strategy_spec_service`

## 15.2 次级风险

1. 云端 preview/simulation 数据源不足
2. bundle 兼容矩阵定义不完整
3. 云端 parquet 数据覆盖范围不足
4. 本地 runtime 和 Studio compiler 版本漂移

### 对策

1. 用 `Runtime Profile` 显式描述支持矩阵。
2. 导出和导入都做双向兼容性校验。
3. `release_metadata` 写入 `compilerVersion/runtimeFamily/runtimeVersion`。

---

## 17. 建议的落地顺序

严格建议按以下顺序执行：

1. 契约与骨架
2. 云端 Package/Compile
3. 云端 Preview/Simulation
4. Export/Compatibility
5. 本地 Import
6. 本地 Deployment/Runtime
7. Orders Attribution/Performance
这个顺序的原因很明确：

- 先保证跨域交付物稳定；
- 再保证云端独立可用；
- 最后接本地运行时；
- 避免一开始就跨云端、本地、订单、绩效一起改，导致阶段不可验证。

---

## 18. 最终验收标准

当以下场景全部成立时，说明目标达成：

### 17.1 云端独立 Studio 验收

仅部署云端 `Studio` 相关组件时，能够：

1. 创建 package/version
2. validate/compile
3. preview/simulation
4. 发布并导出 bundle

且整个流程不调用本地交易主系统。

### 17.2 本地独立 Runtime 验收

仅部署本地运行时相关服务时，能够：

1. 导入 bundle
2. 校验兼容性
3. 创建 deployment
4. 启动 runtime
5. 完成订单归因和绩效记录

且整个流程不要求本地存在 `Studio` 页面或 `strategy_studio_service`。

### 17.3 端到端验收

完整闭环：

1. 云端设计并导出 `SPEC V2`
2. 本地导入
3. 本地部署
4. 本地运行
5. 本地查看绩效与审计

全过程只通过 `SPEC Bundle` 交付，不通过临时 Redis 消息、页面绑定或人工补配置完成。
