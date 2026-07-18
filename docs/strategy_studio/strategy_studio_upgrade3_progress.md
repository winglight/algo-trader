# Strategy Studio Upgrade3 进度核对与缺口清单

更新时间：2026-05-21

本文基于以下事实重新核对：

- 设计目标：`docs/strategy_studio/strategy_studio_upgrade3.md`
- 详细方案：`docs/strategy_studio/strategy_studio_upgrade3_design_plan.md`
- 当前代码：`frontend-studio`、`cloud/backend/src/strategy_studio_service`、`cloud/backend/src/agents_service`

本版结论以“仓库当前真实实现”为准，不沿用旧进度文档中过于乐观的描述。

---

## 1. 当前总判断

当前云端 `Strategy Studio` 已经具备“独立前端 + 真实后端 + workflow/preset/release/runtime 多页面入口”的基础骨架，但整体仍然停留在：

- 以 `workflow` 为中心的工作台
- 以旧 `executionProfile + nodes + edges` 为主的数据模型
- 以“可编辑、可校验、可发布一个基础版本”为主的第一阶段实现

距离 Upgrade3 文档定义的目标，即“完整的 SPEC V2 Package Designer / Preset-first / Agent-assisted / Cloud-local decoupled 产品”，还有明显差距。

一句话判断：

- 不是“还有少量扫尾”。
- 而是“骨架已有，但核心产品模型和关键能力还没有做完”。

---

## 2. 已完成项

### 2.1 云端 Studio 基础骨架

已完成：

- `frontend-studio` 已独立存在，具备独立构建链路。
- `strategy_studio_service` 已存在真实 API，不是纯 mock。
- 单用户默认上下文已固定：
  - `user = guest`
  - `workflow context = workflow-context`
- 前端已形成基础逐级视图：
  - `Workflows`
  - `Presets`
  - `Releases`
  - `Runtime`

### 2.2 Workflow 工作台基础能力

已完成：

- workflow 列表与详情加载
- workflow 创建
- workflow 保存
- workflow 校验
- binding resolution 查看
- DAG 画布基础能力
  - 节点拖放插入
  - 节点删除
  - 节点位置持久化
  - 自动布局
  - 直接连线
  - edge 增删
- node config JSON 编辑
- 单节点 debug run
- async workflow run
- run events / node runs / artifact preview 的基础查看

### 2.3 Preset 基础管理能力

已完成：

- preset 列表
- preset 详情
- preset YAML 编辑
- preset validate
- preset import
- preset update
- preset delete
- preset install 到默认 workflow context
- `from preset -> create workflow` 基础闭环

### 2.4 Release / Runtime 基础能力

已完成：

- release package 列表
- release version 列表
- release bundle 详情查看
  - `manifest`
  - `release metadata`
  - `compile diagnostics`
  - `normalized spec`
  - `compiled spec`
- runtime summary 基础查询
- deployment 列表基础展示

### 2.5 Agent 底层能力的一部分

已完成但主要在后端：

- `cloud/backend/src/agents_service` 已有围绕 Strategy Studio 的基础 agent 流程
- 已有自然语言 -> strategy intent -> preset YAML 的生成链路
- 已有：
  - `generate_preset_yaml`
  - `create_workflow_from_preset`
- agent 生成 preset 时已经会走 preset 校验/修复流程

注意：

- 这里说的是“后端能力已存在一部分”，不是“Studio 前端产品已经完成接入”。

### 2.6 本轮已修正

2026-05-19 本轮已完成：

- 从云端 `workflow` 页面移除 `Check Compatibility`
- 移除对应 runtime profile 下拉框
- `Publish SPEC` 不再被 compatibility 结果阻断
- runtime 页面不再继续暴露这组 compatibility UI

原因：

- Upgrade3 的云端 Studio 只服务 `SPEC V2`
- 不需要再把 `V1/V2 compatibility` 混进 workflow 发布流程

2026-05-20 页面结构补正：

- `workflow` 详情页已把 `workflowConfig / universeSpec` 基础字段上移到顶部基础属性区统一展示与编辑
- `Risk / EE / Order Specs` 已从直接 JSON 文本框改为只读摘要卡片 + 模板化弹窗编辑
- `Subscriptions And Simulation` 中 `subscriptions` 已改为只读展示，按 designer 节点派生展示 `MNQ:bars:5m` 这类 runner 兼容格式
- designer 里已新增非运行型的 config block 入口，允许在画布上下文里打开 risk / EE / order / simulation 编辑

注意：

- 这只是前端交互结构补正，不代表 Upgrade3 的完整 P3/P4 已完成。
- simulation 仍不是完整对接到 simulation workflow context 全部模板体系，只是提供了 V2 workflow 内的模板化编辑入口。

---

## 3. 已确认未完成的核心功能

### 3.1 基础设置没有按设计落地

设计文档要求的核心结构是：

- `metadata`
- `workflowConfig`
- `universeSpec`
- `dataSubscriptionSpec`
- `runtimeSpecs`
  - `riskSpec`
  - `eeSpec`
  - `orderSpec`
- `simulationSpec`
- `metricsSpec`
- `tradePlan`
- `runtimeBindings`
- `uiLayout`

当前前端真实可编辑内容主要还是：

- `name`
- `description`
- `executionProfile.symbol`
- `executionProfile.timeframe`
- `executionProfile.duration`
- `executionProfile.mode`
- node config JSON
- edge

因此当前“workflow 基础设置”离设计目标差距很大，用户观察是正确的：

- 很多基础设置字段现在根本看不到
- 更谈不上成体系维护

### 3.2 Designer 还不是完整的 Package Designer

当前 designer 更接近“workflow graph editor”，而不是 Upgrade3 设计中的完整 package designer。

未完成：

- `riskSpec` 专属编辑面
- `orderSpec` 专属编辑面
- `eeSpec` 的完整结构化维护
- `simulationSpec` 的结构化维护
- `workflowConfig / universeSpec / dataSubscriptionSpec` 的结构化编辑
- `tradePlan / runtimeBindings / uiLayout` 的设计级编辑能力
- spec 级联动校验
- node definition / input contract / output contract 的完整设计器视图

### 3.3 Workflow 与 Preset 的同步关系未按设计完成

目前已有：

- `preset -> install -> workflow`

但没有完成：

- workflow 修改后自动同步到对应 preset
- 只同步 workflow graph / execution 相关部分
- 基础设置不自动回写 preset
- preset/version/source lineage 的清晰显示
- preset 与 workflow 的双向差异展示

这部分正是 Upgrade3 里非常关键但目前缺失的能力。

### 3.4 Release 模型仍然偏旧

当前虽然有 release 页面，但实际语义仍然强依赖旧的 workflow-release 模型。

未完成：

- 真正以 `package / package_version` 为中心的一等对象模型
- package manifest 正式持久化与独立查询
- package/version 与 workflow/preset 的正式映射关系
- 最终形态的 export/import 契约
- package 级 diff / version compare / normalized spec diff

### 3.5 Runtime / Preview / Simulation 还不是设计目标形态

当前只有基础 runtime summary / deployment snapshot / workflow run 能力。

未完成：

- preview run 正式产品形态
- simulation run 正式产品形态
- artifacts 的完整分析面板
- parameter sweep
- cloud 侧完整历史回放工作流
- 更成熟的 runtime event / run detail / metrics 视图

### 3.6 Agent 前端集成没有完成

当前后端已有部分 agent 能力，但 Studio 前端没有形成完整产品闭环。

未完成：

- 在 Studio 前端直接通过 agent 进行自然语言描述 -> 生成 preset
- 生成后可审阅、校验、确认导入
- 生成后直接衍生 workflow
- agent 执行日志 / 中间产物 / 审计可视化

进一步核对结果：

- `frontend-studio` 页面上虽然出现了 “Modify Preset / Modify Workflow” 按钮，但 `cloud/backend/src/agents_service/service.py` 真实只实现了：
  - `generate_strategy_intent`
  - `generate_preset_yaml`
  - `create_workflow_from_preset`
- 并没有实现面向已有 preset/workflow 的 V2 revision action，也没有独立的 workflow patch / preset patch 写回链路。
- 因此此前如果把 P3 agent modification 视为“已完成”，这是与当前代码不符的。

### 3.7 新需求：Agent 修改 Preset / Workflow 未开始

这是本轮新增需求，当前未完成：

- 通过 agent 修改已有 preset
- 通过 agent 修改已有 workflow
- 让 agent 明确知道“修改目标对象是谁”
- 生成 patch / diff 而不是整块覆盖
- 用户确认后写回
- 保留审计轨迹与版本来源

这部分目前仓库里没有完整前端交互闭环，也没有明确的 Studio 产品流。

---

## 4. 后端与模型层仍未完成的部分

### 4.1 Strategy Studio Service 仍未完全升级到 Upgrade3 正式模型

虽然已有可用 API，但整体仍不是最终模型。

未完成：

- package/version 专属正式数据结构
- cloud domain 专属的完整 package lifecycle
- preset/workflow/package/version/deployment 的清晰对象边界
- 更完整的 compile/normalize/export 正式接口

### 4.2 云端市场数据与仿真分层未完全成型

设计文档强调 `parquet-first` 的云端数据方案，但当前还没形成完整、明确、产品化的数据适配层。

未完成：

- 独立可复用的云端 market data adapter 产品层
- preview / simulation 对 parquet 数据的正式产品化读写路径
- 白名单 symbol / timeframe / 数据范围的治理界面

### 4.3 风控与订单 spec 仍未成为一等对象

虽然通用 schema 中已经出现 `workflowConfig / universeSpec / simulationSpec` 等字段，但在 Studio 实际产品中没有完整闭环。

未完成：

- `riskSpec` 的独立编辑、校验、预览
- `orderSpec` 的独立编辑、校验、预览
- 这些 spec 与 workflow graph 的联动关系
- spec 引用与 spec 内联两种模式的正式支持

---

## 5. 之前进度文档里需要纠正的地方

旧版进度文档里有几处表述需要纠正：

- 不能把“有 compatibility API 和前端联调”当成正确方向上的已完成能力
  - 对当前云端 Studio 产品目标来说，这组 UI/流程本身就不应该继续保留在 workflow 发布路径里
- 不能把“存在 preset 管理页面”视为 preset-first 产品已经成型
  - 目前只是基础 CRUD + install
- 不能把“有 React Flow”视为 package designer 已完成
  - 目前仍缺少 runtime specs / basic settings / package object model
- 不能把“agent service 已有 preset 生成链路”视为前端 agent 体验已完成
  - 当前更多是底层能力储备

---

## 6. 真实剩余工作清单

按优先级排序，建议剩余工作应理解为下面几大块，而不是零散扫尾：

### P0：把数据模型先拉正

- 从旧 `workflow` 模型继续过渡到 Upgrade3 所需的 package-oriented 模型
- 在前后端统一对象：
  - `preset`
  - `workflow`
  - `package`
  - `version`
  - `deployment`
- 明确哪些字段属于：
  - 可同步到 preset
  - 只属于 workflow
  - 只属于 package/version

### P1：补齐基础设置与 runtime specs 编辑面

- `metadata`
- `workflowConfig`
- `universeSpec`
- `dataSubscriptionSpec`
- `riskSpec`
- `eeSpec`
- `orderSpec`
- `simulationSpec`

这部分不补齐，designer 再做更多画布细节也会失焦。

### P2：完成 preset/workflow 同步与差异策略

- `preset -> workflow` 安装
- `workflow -> preset` 受控同步
- 基础设置不自动同步
- workflow graph / runtime specs 的同步规则
- diff / patch / confirm 流程

### P3：接入 Agent 产品流

- 自然语言 -> preset
- 自然语言 -> 修改 preset
- 自然语言 -> 修改 workflow
- agent 输出 diff / patch / explanation / validation
- 人工确认后写回

### P4：完善 package/version/release/runtime 正式产品面

- package/version 视图
- version compare / diff
- release/export/import 正式语义
- preview/simulation/parameter sweep
- runtime event / performance / deployment 管理强化

2026-05-21 本轮已完成的本地 P4 主路径：

- `strategy_spec_service` 已支持 `POST /spec/packages/import` 的 JSON 与 multipart 文件上传两种导入方式
- 云端 bundle 与本地 create-from-spec bundle 已统一写入 `releaseMetadata.signature`
- 本地 import/install-update 已执行 `specHash + signature + compatibility` 诊断，并把 import diagnostics 持久化到 version registry
- 本地 package/version registry 已能在 version 详情里查看：
  - import source
  - remote version metadata
  - installed from release URI
  - import diagnostics
- 主程序 `/specs/*` 代理链路已可透传本地 package import / check-updates / install-update / package detail
- 本地前端 `SPEC Runtime` 页面已补齐：
  - 本地 SPEC package 列表/详情
  - update diagnostics 展示
  - import diagnostics 展示
  - bundle JSON 导入
  - bundle 文件上传导入

---

## 7. 结论

截至 2026-05-20，Upgrade3 的真实状态应定义为：

- “Studio 已有独立运行骨架，preset CRUD、workflow 编辑、基础 release/runtime 展示可用”
- 后端已存在 V2 agent session / preset revision / workflow revision 能力，以及云端 release feed / bundle export / compatibility 主路径
- 但 P3 所要求的云端 Studio agent 产品面并未真正完成：
  - agent 仍主要停留在 `Presets` 页的调试型入口
  - 没有进入 workflow 主编辑流
  - 没有形成清晰的自然语言生成 / 修改 / 审核 / 应用产品闭环
- P4 中“本地 import / install / package registry”的主路径现已补齐
- 但“完整的 SPEC V2 Package Designer、preset/workflow 同步体系、runtime specs 设计器化、preview/simulation 完整产品面、deployment 自动切换策略”仍未完成

因此当前最准确的判断是：

- 已完成：基础产品壳、workflow 详情编辑重构、P3 release/bundle/compatibility 主路径、P4 本地 import/install/package registry 主路径
- 未完成：Upgrade3 的 preview/simulation/deployment 正式产品模型与剩余关键能力

如果继续推进，下一阶段应集中在：

1. preview/simulation/package lineage 的完整闭环
2. workflow designer 中的 config 节点化编辑
3. deployment 生命周期与运行中切换治理
4. package/version/deployment/position_group 的完整绩效与归因面
