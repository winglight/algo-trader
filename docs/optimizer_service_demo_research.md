# Optimizer 服务 Demo 代码调研

## 1. 基线与目标
- 《项目开发规范与基线说明》要求各服务围绕 FastAPI 微服务、Redis 消息总线与统一日志/存储设施构建闭环能力，Optimizer 服务也需复用相同的架构基线。【F:docs/specification.md†L1-L64】
- 《开发计划》将“Optimizer | Demo 代码调研”列为 Optimizer 阶段首个任务，是规划优化任务调度与 API 之前的前置调研工作。【F:docs/开发计划.md†L68-L74】

## 2. Demo 代码结构梳理
### 2.1 任务提交与结果缓存
- `OptimizerService` 封装 Redis 事件流与 MariaDB 查询，提交任务时写入 `stream:optimizer:events`、检查策略配置/参数空间/历史指标并读取训练数据；完成后将最优参数与指标写入 `hash:optimizer:result:{task_id}` 并返回结果响应模型。【F:demo/optimizer/main.py†L353-L467】
- Redis 查询返回的映射会经过 `_parse_mapping`、`_stringify_mapping` 等工具在 JSON 与字符串之间转换，保障数据在 Redis 中保持可读性，同时 `_compute_score`、`_first_value` 辅助生成 Demo 版打分与参数选择。【F:demo/optimizer/main.py†L86-L137】【F:demo/optimizer/main.py†L403-L447】

### 2.2 DOM 数据前置校验
- `_extract_dom_requirements` 会从策略 ID 与配置中递归提取 DOM 标识、标的符号及起止时间，结合 `_coerce_symbol`、`_coerce_datetime`、`_ns_to_date/_iso` 等工具函数标准化参数。【F:demo/optimizer/main.py†L139-L290】
- `_ensure_dom_training_data` 使用 Market Data 存储工具检测 DOM 目录是否存在、覆盖区间是否满足训练需求、并尝试读取样本快照，若缺失即抛出 `OptimizerDataError`，引导用户补齐行情基础数据。【F:demo/optimizer/main.py†L293-L351】

### 2.3 FastAPI 应用集成
- `create_app` 负责加载环境变量、准备模板/静态目录、挂载 Demo 路由 `src.optimizer_service.router`，并额外暴露 `/api/optimizer/tasks` 与 `/api/optimizer/tasks/{task_id}/result` 两个 Demo API，对 `OptimizerService` 的异常统一转换为 HTTP 状态码。【F:demo/optimizer/main.py†L470-L534】
- 应用根路由与 `/compare` 页面根据模板存在情况返回 HTML 响应，当资源缺失时提供占位提示，说明 Demo UI 仍在搭建阶段。【F:demo/optimizer/main.py†L521-L534】

### 2.4 DOM 覆盖巡检与 CLI 工具
- `collect_dom_coverage`/`print_dom_coverage` 组合通过 `src.optimizer_service.metadata` 提供的接口遍历可用标的，输出覆盖区间、文件列表及错误信息；CLI 解析 `--dom-coverage`、`--dom-limit` 参数，用于离线快速排查 DOM 数据。【F:demo/optimizer/main.py†L541-L654】
- CLI 在检测模式外默认启动 Uvicorn 服务，并以 Loguru 简易配置输出启动日志，便于本地演示或联调。【F:demo/optimizer/main.py†L624-L654】

### 2.5 前端控制台交互
- `optimizer_ui/static/js/main.js` 预置基础参数模板、特征指标模板与格式化工具，作为 Demo 前端渲染计划与指标标签的元数据来源。【F:demo/optimizer/optimizer_ui/static/js/main.js†L1-L120】
- `OptimizerApp` 负责初始化 DOM 覆盖表单、计划表格与刷新按钮，启动时并行加载 `/api/optimize/metadata`、`/api/optimize/plans` 数据源，渲染指标标签与计划列表并绑定交互事件。【F:demo/optimizer/optimizer_ui/static/js/main.js†L179-L320】【F:demo/optimizer/optimizer_ui/static/js/main.js†L536-L586】
- DOM 覆盖检查通过调用 `/api/optimize/dom/coverage` 返回的结果更新状态面板、统计摘要与文件明细，并对异常响应给出提示语和重试入口。【F:demo/optimizer/optimizer_ui/static/js/main.js†L321-L520】

## 3. 现有能力评估
- **任务链路已闭环**：Demo 服务已经模拟从任务提交、事件流记录、训练数据加载到结果缓存的流程，可直接映射到正式服务的消息/存储接口。【F:demo/optimizer/main.py†L353-L467】
- **数据依赖提示完善**：DOM 覆盖校验覆盖符号识别、时间区间与目录完整性，为未来服务化提供了严谨的前置条件检查逻辑。【F:demo/optimizer/main.py†L211-L351】
- **运维工具初具雏形**：CLI 与前端 DOM 覆盖面板均支持快速核查数据可用性，降低优化任务失败的排障成本。【F:demo/optimizer/main.py†L541-L654】【F:demo/optimizer/optimizer_ui/static/js/main.js†L321-L520】

## 4. 后续工作建议
1. 抽象 `OptimizerService` 对 Redis/MariaDB 的依赖为项目统一的客户端与仓储接口，替换 Demo 中的全局函数引用，便于注入重试/监控能力。【F:demo/optimizer/main.py†L353-L404】
2. 基于 `_ensure_dom_training_data` 的校验结果设计标准化错误码与补数指引，并与 Market Data 服务的补数 API 结合，实现自动触发或提示回补任务。【F:demo/optimizer/main.py†L293-L351】
3. 按《开发规范》要求复用主程序的路由前缀与认证机制，重新规划 `/api/optimizer`、`/api/optimize` 等接口命名，确保前后端访问路径一致并纳入统一文档与权限控制。【F:docs/specification.md†L1-L64】【F:demo/optimizer/optimizer_ui/static/js/main.js†L536-L586】
