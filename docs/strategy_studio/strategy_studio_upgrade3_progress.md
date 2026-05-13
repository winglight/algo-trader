# Strategy Studio Upgrade3 进度核对与剩余清单

更新时间：2026-05-13

## 1. 当前真实进度

基于当前仓库代码与本轮实现，云端 `studio` 的真实进度如下：

### 已完成

- `strategy_spec_service` 已存在，`healthz / readyz / service-info` 已落地。
- `strategy_spec_service` 已有：
  - bundle import
  - package/version 查询
  - 手动 check updates / install update
  - deployment create / list / detail / start / stop
  - runtime events / runtime summary / performance summary 的最小 API
- 主程序前端已新增 `SPEC Runtime` 页面，并已接入：
  - SPEC package 列表 / 详情 / version 列表
  - 新建 SPEC package（from raw spec）
  - 编辑已安装 version 的完整 bundle 并覆盖保存
  - 导入外部 bundle JSON
  - 云端 check updates / install update
  - deployment create / list / detail / start / stop
  - runtime events 列表
  - performance summary 最小面板
  - `/strategies` 主页面中的 SPEC 策略列表入口
- `frontend-studio` 已存在独立前端目录、独立脚本与独立构建链路。
- `frontend-studio` 已接入真实 `strategy_studio_service` API，而不是静态 mock。
- 云端前端已经支持：
  - 在无登录阶段固定使用默认 `guest / guest-default-workspace`
  - 选择 `workflow` 进入详情
  - 修改 workflow 基础字段与 execution profile
  - 编辑当前 node 的 config JSON
  - 保存 workflow
  - 执行 workflow validate
  - 查看 binding resolution
  - 对选中 node 发起单节点 debug run
  - 发起 async workflow run
  - 查看 event timeline
  - 查看 artifact preview / table / chart 原始 payload
- `frontend-studio` 本轮新增：
  - `Workspace(Home) -> Workflow List -> Workflow Detail` 的逐级导航结构
  - 去掉多 workspace 列表入口，页面固定到默认单 workspace
  - 编辑器整体改为浅色主题
  - preset-first 的独立列表/详情入口
  - preset detail / YAML 编辑 / validate / import / update / delete 管理闭环
  - release package/version 的列表/详情入口
  - release bundle 详情查看：`manifest / release metadata / compatibility reports / compile diagnostics / normalized spec / compiled spec`
  - runtime summary / deployment 的列表/详情入口
  - runtime profile registry / compatibility-check API 与前端联调
  - 发布前 runtime compatibility 检查与前端阻断式 publish 逻辑
  - 基于 `@xyflow/react` 的可视化 DAG 画布
  - 节点拖放插入、节点删除、节点位置持久化、自动布局
  - 画布直接连线 + edge 新增 / 删除前端操作面
  - stage job `collect / analyze` 前端界面与 API 对接
  - artifact `candles_with_markers` 轻量图形化面板，保留原始 chart payload 调试视图
- `frontend-studio` 真实校验已通过：
  - `./frontend-studio/node_modules/.bin/tsc -p frontend-studio/tsconfig.json --noEmit`
  - `cd frontend-studio && npm run build`

### 已确认的实现约束

- `workspace` 不再与 `workflow` 一对一。
- `create_workflow()` 不会再隐式新建 `workspace`。
- `save_workflow()` 不会再把 workspace 名称改成 workflow 名称。
- 当前默认运行模型固定为：
  - `user = guest`
  - `workspace = guest-default-workspace`

## 2. 仍未完成的清单

以下内容仍然没有完成，属于后续开发项：

### 云端前端

- DAG 画布虽然已支持拖放与直接连线，但还没有完全达到主前端旧版 `StrategyStudioPage` 的交互深度。
- stage job 目前是前端可触发/查看结果，但还不是完整的执行编排工作台。
- workflow 详情里的 node 级 definition / input mapping / output contract 仍未拆成更细的三级详情页。
- artifact 图表已有轻量图形化面板，但还不是最终完整的数据分析看板。
- release bundle 已可查看 metadata / compatibility / compile diagnostics / normalized spec / compiled spec，且已接入基本的导出前 runtime compatibility 阻断链路，但还没有形成更细的 compatibility drill-down / 矩阵说明 / 差异解释视图。
- normalized spec diff 仍未实现。

### 云端后端

- 当前 `strategy_studio_service` 仍是升级 3 的种子实现，不是最终的 package/version 专属后端模型。
- `package / version / compile diagnostics / compatibility / export` 仍然混在现有 workflow-release 语义里，没有完全按文档拆到最终目标接口。
- 云端 preview / simulation 虽已有运行基础，但还没有完整对齐文档中的 `preview run / simulation run / artifacts / parameter sweep` 独立产品形态。
- `parquet_market_data_adapter` 的独立云端数据适配层没有按升级 3 文档完全成型。
- runtime profile registry / compatibility-check API / export bundle 基本阻断链路已打通，但还不是最终的 package/version 专属正式模型。
- package manifest / normalized spec / compiled spec / release metadata 还没有全部提升为云端正式一等对象。

### 本地运行域

- 主程序前端虽然已补出 `SPEC Runtime` 工作台，并已具备新建 / 编辑 / 导入 / deployment 的基础闭环，但还没有拆成更细的独立 `SPEC Packages / Deployment Manager / Runtime Events / Performance` 最终信息架构。
- `strategy_spec_service` 已有最小 deployment / runtime / performance API，主程序前端也已接上 package/detail/update/deployment/runtime/performance 基础交互，但还没有接入真实 runtime 执行、deployment heartbeat、performance 聚合与 position_group 归因。
- 云端 bundle 导出、本地导入、手动检查更新、安装指定版本、切换 deployment 的端到端流程已具备前后端骨架，但还未完全打通真实运行链路。
- compatibility / deployment validation 当前仅以 JSON 快照展示，还没有最终的解释式修复界面。

## 3. 下一步建议顺序

建议继续按下面顺序推进：

1. 把 `frontend-studio` 的 designer 从“基础 React Flow 编辑器”推进到“接近主前端 studio 的完整编排器”。
2. 把 stage job 工作台做成完整的执行编排视图，而不是当前的 stage 卡片触发器。
3. 完成 preset 管理闭环，尤其是导入 / 更新 / 删除。
4. 继续把 stage job 从当前列表/详情推进到完整编排工作台。
5. 继续把 `strategy_spec_service` 从最小 deployment 状态管理推进到真实 runtime / heartbeat / performance 闭环，并把主前端 `SPEC Runtime` 拆成更完整的运行态工作台。

## 4. 本轮结论

本轮不是“从零开始搭 frontend-studio”，而是在已有独立云端前端基础上，把页面结构从平铺面板重构成逐级导航，切到单用户单 workspace 模型，并把浅色 React Flow 设计器、DAG/edge/stage job 交互补进来。

距离升级 3 的最终目标还有明显工作量，但云端 `studio` 现在已经从“表单式工作台”推进到了“带层级导航的可视化 workflow 详情页 + 基础编排界面”。
