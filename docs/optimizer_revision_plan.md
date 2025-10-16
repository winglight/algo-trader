# Optimizer 功能改造方案

## 1. DOM 覆盖信息替换 WebSocket 提示
- **后端代理扩展**：
  - 在 `src/server/optimizer.py` 新增 `OptimizerDomCoveragePayload` 模型与 `get_dom_coverage()` 方法，请求下游 `/optimize/dom/coverage` 接口，解析覆盖摘要数据。
  - 在 `src/server/routes/optimizer.py` 注册 `GET /optimizer/dom/coverage`（同时兼容 `/api/optimizer/dom/coverage`），接收 `symbol`、`limit` 等查询参数并调用新代理方法。
- **前端状态与服务**：
  - 在 `frontend/src/services/optimizerApi.ts` 新增 `fetchOptimizerDomCoverage` 请求封装，并定义响应类型。
  - 扩展 `optimizerSlice` 状态树，加入 `domCoverage` 与 `domCoverageStatus`，实现 `loadOptimizerDomCoverage` thunk，在任务切换时自动请求。
- **界面改造**：
  - 将任务列表头部 WebSocket 徽章替换为 DOM 覆盖信息卡，展示“是否检测到 DOM”“可回测时间范围”“样本数量”等要素。
  - 在任务详情页补充覆盖摘要或跳转链接，当缺少数据时给出提示。
- **测试与文档**：
  - 为新路由及客户端编写单元测试，模拟正常与错误响应。
  - 更新 `docs/optimizer_service/optimizer_service_integration.md` 说明 DOM 覆盖的获取与展示流程。

## 2. 优化器页面配色调整为浅底深字
- **样式重写**：
  - 重构 `OptimizerJobForm.module.css`、`OptimizerJobList.module.css`、`OptimizerJobDetail.module.css`，使用浅色背景（`var(--color-surface)`）与深色文字（`var(--color-text-primary)`），去除半透明黑底与浅色字体。
  - 检查复用组件（如 `PanelCard`、`PageHeader`），确保与浅色主题一致。
- **组件联动**：
  - 更新 `OptimizerJobForm.tsx` 等组件，移除硬编码颜色类名，必要时提取浅色输入组件以便复用。
- **可视化校验**：
  - 更新 Storybook/Jest Snapshot 确认视觉稳定，如有条件提供页面截图。
- **规范说明**：
  - 在 UI 指南或 README 中记录新的配色约定，提醒后续开发遵循浅底深字的设计。

## 3. 支持基础/特征双层参数空间与计划功能
- **数据模型升级**：
  - 在 `src/optimizer_service/schemas.py` 引入 `OptimizerParameterSpaceModel`，区分 `base` 与 `features` 两层结构，并提供扁平化工具以供回测引擎使用。
  - 更新 `OptimizerJobRequest`、`OptimizerTaskDefinition`、`OptimizerJobSnapshot` 等结构，保持嵌套参数并兼容旧版单层格式。
- **引擎与存储**：
  - 调整 `GridSearchBacktestEngine`，先对基础参数做笛卡尔积，再组合各 feature 参数，输出包含 Sharpe、最大回撤、收益率排序的完整结果。
  - 更新 `OptimizerJobRepository` 序列化/反序列化逻辑，存储 `{"base": {...}, "features": {...}}` 结构，必要时提供数据迁移兼容旧数据。
- **API 与前端**：
  - 扩展 `OptimizerServiceClient` 与对应路由，完整透传嵌套参数与测试指标。
  - 在前端定义 `OptimizerParameterSpace` 类型，修改 `OptimizerJobForm` JSON 校验，可直接粘贴示例结构并拆解展示。
  - 更新详情页展示组合结果，支持按 Sharpe、回撤、收益率排序。
- **计划（Plan）功能复刻**：
  - 新增计划列表、详情、创建/编辑界面，接入 `/optimize/plans/*`、`/optimize/plans/{id}/run` 等接口，实现定时执行与历史记录查看。
  - 为计划管理建立独立的 Redux slice，覆盖创建、启动、停止、删除等操作的异步流程。
- **结果导出与测试**：
  - 在任务与计划详情中提供 CSV/JSON 导出，方便离线分析。
  - 编写后端与前端单元/集成测试覆盖参数解析、组合、计划操作等关键路径。

以上改造完成后，可实现 DOM 覆盖状态展示、浅色可读的界面、双层参数空间自动组合测试以及计划管理，与原版 optimizer 功能保持一致。
