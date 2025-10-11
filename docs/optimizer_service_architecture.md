# Optimizer 服务架构与任务调度设计

`Optimizer Service` 负责承接策略参数寻优任务、协调队列消费、并向消息总线发布进度/结果。该实现基于统一的配置体系、队列管理组件以及可替换的优化引擎，保证与现有微服务基线保持一致。

## 核心组件

- **配置加载（`OptimizerServiceSettings`）**：通过 `load_optimizer_service_settings` 读取环境变量，支持服务信息、CORS、进度/结果发布开关以及队列参数（名称、可见性超时、重试策略、工作线程并发度等）。配置默认值与 `QUEUE_*` 全局变量兼容，可按需覆盖。 【F:src/optimizer_service/config.py†L1-L125】
- **领域模型（`OptimizerJobRequest`、`OptimizerTaskDefinition`、`OptimizerJobSnapshot`）**：封装任务提交、排队元数据与外部可见状态快照；所有参数空间均序列化为不可变元组，便于在内存中复用并避免并发修改。 【F:src/optimizer_service/models.py†L1-L103】
- **服务编排（`OptimizerService`）**：
  - 负责接收任务、写入内存状态表 `_jobs`、并将任务以标准化 payload 投递至 `TaskQueue`。
  - 消费队列消息时维护状态机（`pending → running → completed/failed`），并在进度/结果发生变化时调用可选 `Publisher` 推送。内置的进度回调 `_ServiceProgressReporter` 会将优化引擎上报的阶段性进度同步到内存/数据库并广播。默认提供 `SimpleOptimizerEngine`，用于在引入真实引擎之前完成调度链路验证。 【F:src/optimizer_service/service.py†L1-L229】
- **回测引擎（`GridSearchBacktestEngine`）**：基于历史价格序列执行参数网格搜索，支持“均值回归”“动量”两类内置策略，并输出收益率、年化收益、波动率、Sharpe、最大回撤、胜率等指标，最终返回最优参数组合及详细评估列表。进度回调会在每次组合评估后报告阶段性完成度。 【F:src/optimizer_service/backtest.py†L1-L219】
- **工作线程封装（`OptimizerWorker`）**：包装 `QueueWorker`，继承统一的轮询/重试语义，实现 `start/stop` 控制接口，便于后续集成生命周期管理。 【F:src/optimizer_service/worker.py†L1-L29】
- **结果持久化（`OptimizerJobRepository`）**：封装 SQL 读写、JSON 序列化与结果恢复逻辑，保证优化任务的参数空间、进度、错误及结果指标在服务重启后仍可查询。默认 schema 提供任务与结果载荷字段，便于扩展统计数据。 【F:src/optimizer_service/repository.py†L1-L154】
- **FastAPI 应用与路由（`create_app`、`/optimizer/tasks`）**：生命周期内注入日志、Redis、数据库与队列资源，自动启动 `OptimizerWorker` 并对外暴露任务提交、查询与结果下载接口。 【F:src/optimizer_service/application.py†L1-L118】【F:src/optimizer_service/routes/tasks.py†L1-L57】

## 执行流程

1. 客户端调用 `submit_job`，服务生成唯一 `job_id`，创建 `OptimizerTaskDefinition` 并写入队列，同时广播初始进度（0%）。
2. `OptimizerWorker` 读取队列消息，回调 `OptimizerService.handle_queue_message`，状态切换为 `running` 并发布 10% 进度。
3. 优化引擎执行参数寻优，返回 `OptimizerJobResult`；服务根据结果更新状态、封存快照并广播最终进度/结果。发生异常时转入 `failed` 状态并记录错误消息。
4. 上层 API 或主程序可通过 `get_job`、`list_jobs` 读取快照，或订阅 `optimizer.progress` / `optimizer.result` 通道获取异步通知。

## 后续工作指引

- 在“API 与结果持久化”阶段接入统一数据库/Redis 仓储，服务启动时会恢复上次未完成的任务并重新入队执行，同时同步持久化状态。 【F:src/optimizer_service/service.py†L92-L129】
- 结合真实的优化器实现替换 `SimpleOptimizerEngine` 或扩展 `GridSearchBacktestEngine`，并在执行过程中追加阶段性进度（如参数组合数量、采样数等）。
- 与主程序聚合时可直接复用 `OptimizerWorker` 控制接口，结合 `AppResources` 在 FastAPI 生命周期内启动/回收队列消费者。
