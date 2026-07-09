# Strategy Studio Phase 1 实现差距核对

基准文档：

- [strategy_studio_upgrade.md](/Users/chenyu/work/opensource/algo-trader/docs/strategy/strategy_studio_upgrade.md)

## 已完成

### 后端

- 已新增 `workflow-first` CRUD API：
  - `GET /strategy-studio/workflows`
  - `POST /strategy-studio/workflows`
  - `GET /strategy-studio/workflows/{workflow_id}`
  - `PUT /strategy-studio/workflows/{workflow_id}`
  - `DELETE /strategy-studio/workflows/{workflow_id}`
- 已新增 `workflow definition` 第一阶段字段：
  - `category`
  - `status`
  - `entryWorkflow`
  - `executionProfile.duration`
  - `executionProfile.timezone`
  - `outputContract`
  - `layout`
  - `settings`
- 已支持默认 `Trend Tracker` workflow definition 加载
- 已支持创建、复制、删除、保存 workflow
- 已新增独立 store 与独立 config key：
  - `strategy_studio.workflow_definitions`
  - `strategy_studio.publish_bindings`
  - `strategy_studio.workflow_runs`
- `workflow CRUD`、`binding`、`run` 的主持久化路径已经不再依赖 `workflow context.workflowDefinitions / binding / workflowRuns`

### 前端

- 左侧入口已从“策略列表”改成“工作流列表”
- 主页面已改成：
  - `Workflows`
  - `Editor`
  - `Run Inspector`
  - `Publish`
  - `Templates`
- `Workflows` 页已优先编辑 workflow definition，而不是策略对象
- 已支持新建 workflow、克隆 workflow、删除 workflow
- 已默认以 `Trend Tracker` 作为 workflow definition 加载

### 运行态

- 页面重新打开后，definition 默认不再展示历史 completed 状态
- 只有显式选中 run 时，才展示 run 结果

## 未完成

### 1. 持久化模型仍未真正替换成文档中的独立表

文档目标：

- `studio_workflow_definitions`
- `studio_workflow_versions`
- `studio_workflow_runs`
- `studio_workflow_run_nodes`
- `studio_workflow_publish_bindings`
- `studio_artifacts`

当前实现：

- 已拆成独立 store，但仍然落在 `config` 表的独立 key 和本地 JSON 文件
- 还没有落成文档中的独立数据库表
- `workflow_versions / workflow_run_nodes / artifacts` 仍未独立建模

结论：

- Phase 1 后端主存储路径已经从 workflow context 中拆开
- 但还没到文档定义的正式表结构层级

### 2. 旧 workflow context 还不是只读转换器

文档目标：

- 旧 workflow context 只做只读兼容转换

当前实现：

- workflow 主对象已经从独立 store 读取
- 但页面兼容字段、stage 调试链路、策略草稿生成仍依赖 workflow context
- workflow context 仍然是可写的兼容容器，不是只读转换器

结论：

- 目前属于“读写兼容容器”
- 还没收敛到文档要求的“只读转换器”

### 3. API 还没完全覆盖文档里的第一阶段目标集合

文档列出的第一阶段/后续基础 API 中，当前缺少：

- `POST /strategy-studio/workflows/{workflow_id}/clone`
- `POST /strategy-studio/workflows/{workflow_id}/validate`
- `POST /strategy-studio/workflows/{workflow_id}/draft-version`
- `POST /strategy-studio/workflows/{workflow_id}/archive`

当前实现方式：

- `clone` 通过 `POST /strategy-studio/workflows` + `cloneFromWorkflowId` 完成
- `validate` 已支持 workflow scoped 路由
- `run` 已支持 workflow scoped 路由
- `binding` 已支持 workflow scoped 路由

结论：

- 功能上可用
- 路由形态还未完全对齐文档

### 4. Publish 仍不是独立 binding 模型

文档目标：

- `workflow_publish_binding` 成为独立对象

当前实现：

- 页面语义已经改成 Publish
- 后端 binding 主存储已经拆到独立 binding store
- 前端主链路也已经切到 workflow scoped binding API

结论：

- 前端语义已切换
- 后端领域模型尚未切开

## 建议的下一步

1. 把独立 store 继续升级成独立 repository / 独立表，而不是 `config` key。
2. 把 `validate/run/publish` 改成文档中的 workflow scoped 路由。
3. 让 workflow context 退化成只读兼容转换器，再进入 Phase 2 的 run-node 细化与 Phase 3 的 artifact 体系。
