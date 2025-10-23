# 趋势概率预测策略系统开发计划

本文档基于《趋势概率预测策略系统设计》中提出的整体架构，给出从零实现到上线运维的完整开发计划。计划按模块拆分每一步的实现目标、涉及的文件/类/方法、需要的配置变更以及建议的验证测试，确保开发团队可依照本文完成全量交付。

## 0. 开发前置准备

### 0.1 代码结构与依赖梳理
- **目标**：确认现有仓库结构、依赖清单以及复用模块。
- **操作与文件**：
  - 阅读 `docs/specification.md`、`docs/optimizer_service/optimizer_service_architecture.md`、`docs/strategy/strategy_module.md`，明确 Optimizer/Strategy 服务扩展点。
  - 查看 `src/strategies/templates.py`、`src/strategies/dom_strategy.py` 获取策略模板与风险管理示例；阅读 `src/optimizer_service/`、`src/market_data/` 了解任务调度与数据接口。
- **配置**：无代码改动，确保虚拟环境安装基础依赖。
- **验证**：运行 `pytest -k "optimizer or strategy"` 现有测试，确认基线通过。

### 0.2 新依赖评估
- **目标**：评估 PyTorch、强化学习与卡尔曼滤波等新增依赖的版本。
- **操作与文件**：
  - 更新 `requirements.txt`，添加 `torch`（根据部署环境选择 CPU/GPU 版本）、`numpy`, `pandas`, `filterpy`（或实现自定义卡尔曼滤波）。
  - 对 `docker/optimizer/Dockerfile`、`docker/strategy/Dockerfile`（如存在）添加对应依赖安装指令。
- **配置**：在 `config/optimizer_service.yml`、`config/strategy_service.yml` 预留 `MODEL_STORAGE_ROOT`、`TREND_MODEL_DEFAULTS` 等字段。
- **验证**：执行 `pip install -r requirements.txt`（或 `poetry install`），本地确保构建通过；如使用 Docker，构建镜像 `docker build -f docker/optimizer/Dockerfile .`。

## 1. 数据与特征处理层

### 1.1 创建数据包骨架
- **目标**：建立 `src/ai/trend_probability/data/` 包，定义基础接口。
- **文件与类**：
  - 新增 `src/ai/trend_probability/__init__.py`、`data/__init__.py`。
  - 创建 `src/ai/trend_probability/data/dataset_manager.py`，定义 `DatasetManager`, `DatasetSplit` 数据类。
- **实现要点**：
  - `DatasetManager` 提供 `load_data(symbol, start, end, timeframe)`、`split(train_ratio, val_ratio, chronological=True)`、`iter_batches(split, batch_size, shuffle, device)` 方法。
  - 与 `data/market-data` 目录中的 Parquet 文件、`MarketData` 服务接口对接，若缺失调用回补任务。
- **测试**：
  - 新增 `tests/ai_predicting_model/test_dataset_manager.py`，使用 `tmp_path` 构造假数据，验证加载、切分、批量迭代功能。
  - 覆盖缓存命中与缺失回补分支（可通过 mock `MarketData` API）。

### 1.2 特征提取模块
- **目标**：实现设计中提到的 DOM+K线特征。
- **文件与类**：
  - `src/ai/trend_probability/data/feature_extractor.py`，包含 `FeatureExtractor`, `SlidingWindowTransformer`。
- **实现要点**：
  - `extract_features(dom_sequence, kline_sequence)` 调用现有 `DOMAnalyticsProcessor` 计算 OFI/OBI、价差、成交量等指标。
  - `extract_sequence_features(sequence_length, dom_series, kline_series)` 输出滑窗张量，兼容 RNN/RL。
  - `build_label(series, horizon, mode)` 支持监督标签与强化学习奖励构建。
  - `update_features(snapshot, tick)` 支持实时增量更新。
- **测试**：
  - `tests/ai_predicting_model/test_feature_extractor.py` 验证指标计算、滑窗维度、标签对齐。
  - 集成 `DatasetManager` 进行 smoke test，确保批数据与特征兼容。

### 1.3 卡尔曼滤波器
- **目标**：为趋势估计提供平滑特征。
- **文件与类**：
  - `src/ai/trend_probability/data/kalman.py`，定义 `KalmanFilterEngine`, `KalmanState`。
- **实现要点**：
  - 实现 `initialize(state_mean, covariance)`、`filter_step(observation)`、`smooth(sequence)`，支持离线平滑与实时更新。
  - `attach_to_feature_extractor(extractor)` 将滤波结果注入特征。
- **测试**：
  - `tests/ai_predicting_model/test_kalman_filter_engine.py` 使用线性系统模拟验证滤波正确性。
  - 与 `FeatureExtractor` 联合测试确认特征拼接逻辑。

## 2. 模型实现层

### 2.1 贝叶斯神经网络封装
- **目标**：实现趋势概率预测核心模型。
- **文件与类**：
  - `src/ai/trend_probability/models/__init__.py`。
  - `src/ai/trend_probability/models/bnn.py`：`BNNWrapper`。
- **实现要点**：
  - 构建 PyTorch 模型，支持 Monte Carlo Dropout 或 Bayes by Backprop。
  - 提供 `forward(features, samples=1)`、`predict_probability(features, samples=100)`、`train_step(batch, optimizer, criterion)`。
  - 实现 `save_state(path, metadata)`、`load_state(path)`，保持与 ModelRegistry 兼容。
- **测试**：
  - `tests/ai_predicting_model/test_bnn_wrapper.py` 验证采样均值/方差、保存加载。
  - 使用假数据执行多次推理确保概率输出稳定。

### 2.2 强化学习模型
- **目标**：实现结合 BNN 的策略决策网络。
- **文件与类**：
  - `src/ai/trend_probability/models/rl.py`：`RLModel`, `ReplayBuffer`。
- **实现要点**：
  - `select_action(state, epsilon=None)` 引入不确定度调节。
  - `train_step(batch)` 支持 TD 或策略梯度更新。
  - `update_policy(episodes, env)` 与历史回放环境交互。
  - `integrate_bnn(bnn_wrapper)` 定义联合训练接口。
- **测试**：
  - `tests/ai_predicting_model/test_rl_model.py` 使用简化随机游走环境验证动作选择、梯度下降。
  - `tests/ai_predicting_model/test_rl_bnn_integration.py` 检查 BNN 协同逻辑。

### 2.3 模型配置数据类
- **目标**：集中管理超参数。
- **文件与类**：
  - `src/ai/trend_probability/models/config.py`：`BNNConfig`, `RLConfig`, `TrainingConfig`。
- **实现要点**：
  - 采用 `pydantic` 或 `dataclasses` 定义默认值、验证逻辑。
  - 提供 `from_settings(settings)` 方法读取 `config/*.yml`。
- **测试**：
  - `tests/ai_predicting_model/test_model_config.py` 验证解析、默认值覆盖与非法值校验。

## 3. 训练与评估管线

### 3.1 训练器实现
- **目标**：串联数据加载、模型训练、进度汇报。
- **文件与类**：
  - `src/ai/trend_probability/training/trainer.py`：`Trainer`, `TrainingTask`, `TrainingProgress`。
- **实现要点**：
  - `start_training(config)` 按阶段（BNN预训练→RL主训→验证）运行。
  - `run_epoch(split, stage)` 抽象训练循环，支持断点续训。
  - 集成 `_ServiceProgressReporter` 通过 Redis/队列推送进度。
  - `build_environment(replay_source)` 复用 `StrategyPlaybackEngine`。
- **测试**：
  - `tests/ai_predicting_model/test_trainer_flow.py` 使用 mock 模型验证阶段顺序、回调。
  - `tests/optimizer_service/test_training_progress_reporter.py` 扩展确保进度上报兼容。

### 3.2 评估器
- **目标**：完成训练后评估和报告。
- **文件与类**：
  - `src/ai/trend_probability/training/evaluator.py`：`Evaluator`, `EvaluationReport`。
- **实现要点**：
  - `evaluate_model(model_bundle, dataset)` 计算指标（准确率、收益、夏普、回撤）。
  - `compare_to_baseline(baseline_id, dataset)` 对比旧模型/简单策略。
  - `persist_report(model_registry, metadata)` 保存结果。
- **测试**：
  - `tests/ai_predicting_model/test_evaluator.py` 构造收益曲线验证指标。
  - 与 Trainer 集成 smoke test，确保评估在训练后触发。

### 3.3 训练任务脚本与 CLI
- **目标**：提供命令行/脚本入口调试训练。
- **文件**：
  - `scripts/train_trend_model.py` 或扩展现有 CLI。
- **实现要点**：
  - 支持从命令行读取配置，调用 `Trainer.start_training`。
  - 输出训练日志与模型路径，便于本地验证。
- **测试**：
  - `tests/scripts/test_train_trend_model_cli.py` 使用 `CliRunner` 或 `subprocess` 运行 dry-run（缩短数据/迭代）。

## 4. 模型注册与 API

### 4.1 ModelRegistry 扩展
- **目标**：实现模型存储与版本管理。
- **文件与类**：
  - `src/ai/trend_probability/registry.py`：`ModelRegistry`, `ModelRecord`, `ModelVersionMetadata`。
  - 数据访问层：`src/database/model_registry_repository.py`。
- **实现要点**：
  - `register_model(model_bundle, metrics, config)` 保存文件到 `data/models/trend_probability/`，写入数据库。
  - `list_models(filters)`、`get_model(model_id)`、`activate_model(model_id)`、`archive_model(model_id)`。
  - 支持激活模型软链接（如 `active.pt`）。
- **测试**：
  - `tests/ai_predicting_model/test_model_registry_repository.py` 使用 sqlite 内存库验证 CRUD、激活唯一性。
  - `tests/ai_predicting_model/test_model_registry_storage.py` 验证文件保存与软链接。

### 4.2 REST API 暴露
- **目标**：通过 Strategy/Optimizer 服务提供模型管理接口。
- **文件**：
  - 新增 `src/strategy/routes/models.py` 注册路由；必要时在 `src/strategy/routes/__init__.py` 引入。
  - 更新 `src/strategy/resources.py` 注入 `ModelRegistry` 依赖。
- **实现要点**：
  - `GET /models/`, `GET /models/{id}`, `POST /models/{id}/activate`, `POST /models/deploy`。
  - 结合 FastAPI 依赖注入，返回模型列表、激活状态、部署触发结果。
- **测试**：
  - `tests/strategy/test_model_routes.py` 使用 `TestClient` 覆盖查询、激活、部署。
  - Mock `ModelRegistry`，确保权限/异常处理。

## 5. Optimizer 服务集成

### 5.1 任务模型扩展
- **目标**：支持提交趋势模型训练任务。
- **文件**：
  - 修改 `src/optimizer_service/models.py`，在 `OptimizerJobRequest`、`OptimizerTaskDefinition` 增加 `job_type='trend_model_training'`。
  - 更新 `src/optimizer_service/schemas.py`，新增 `ModelTrainingSubmission`, `ModelTrainingResult`。
- **实现要点**：
  - 确保新字段与数据库表兼容（必要时添加迁移脚本）。
  - 在 Pydantic 模型中增加校验（日期范围、标的、超参约束）。
- **测试**：
  - `tests/optimizer_service/test_training_submission_schema.py` 验证 schema 校验。

### 5.2 Worker 调度逻辑
- **目标**：让 Optimizer Worker 调用 Trainer。
- **文件**：
  - `src/optimizer_service/service.py`、`worker.py`（如存在）。
- **实现要点**：
  - 在 `handle_queue_message` 或 `run_job` 中根据 `job_type` 分支。
  - 调用 `Trainer.start_training`，实时收集进度并更新 `OptimizerJobSnapshot`。
  - 训练完成后调用 `ModelRegistry.register_model`，将模型信息写入任务结果。
- **测试**：
  - `tests/optimizer_service/test_training_job_flow.py` 构造内存队列模拟完整流程。
  - `tests/optimizer_service/test_training_job_failure.py` 模拟异常，确保失败状态写入。

### 5.3 REST 入口与 CLI
- **目标**：允许前端/运维触发训练。
- **文件**：
  - 更新 `src/optimizer_service/routes/tasks.py` 增加 `POST /optimizer/model-training`。
  - 若有 CLI（如 `scripts/optimizer_cli.py`），添加命令 `optimizer model-train`。
- **测试**：
  - `tests/optimizer_service/test_training_route.py` 验证 API 入队逻辑。
  - CLI 测试复用脚本测试。

## 6. 策略服务与实时推理

### 6.1 策略模板实现
- **目标**：提供可部署的实时策略。
- **文件与类**：
  - 新增 `src/strategies/trend_probability.py`：`TrendProbabilityStrategy`（继承 `StrategyTemplate`）。
- **实现要点**：
  - `on_start` 加载激活模型、初始化特征提取、卡尔曼滤波、风险参数。
  - `on_market_event(event)` 调用 `FeatureExtractor.update_features`、`KalmanFilterEngine.filter_step`，再交给 `RLModel.select_action` 生成订单。
  - `generate_orders()` 输出 `OrderSubmissionRequest`，遵循风险限制。
  - `load_model(model_id)` 支持热更新。
- **测试**：
  - `tests/strategy/test_trend_probability_strategy.py` 使用 `StrategyRunner` + mock 数据验证订单生成、风险交互。
  - `tests/strategy/test_model_hot_swap.py` 模拟模型激活切换。

### 6.2 资源注入与订阅配置
- **目标**：让策略服务正确加载新策略。
- **文件**：
  - 修改 `src/strategy/resources.py`，在 `initialise`/`refresh_templates` 注册新策略。
  - 增加 `load_active_trend_model()` 辅助函数，订阅 DOM+K线通道。
- **实现要点**：
  - 将 `ModelRegistry`, `DatasetManager`, `FeatureExtractor` 工厂等依赖注入。
  - 在订阅管理中为新策略开启必要的市场数据订阅。
- **测试**：
  - `tests/strategy/test_resources_register_trend_strategy.py` 验证注册、依赖注入、订阅列表。

### 6.3 策略部署 API 与状态广播
- **目标**：通过 API 管理策略和模型部署。
- **文件**：
  - 更新 `src/strategy/routes/__init__.py` 或相应路由模块。
  - 引入 `POST /strategies/{strategy_id}/models/{model_id}/deploy`。
- **实现要点**：
  - 调用 `TrendProbabilityStrategy.load_model` 或触发重启。
  - 将部署事件广播到 Redis/通知服务。
- **测试**：
  - `tests/strategy/test_strategy_model_deployment.py` 验证 API 响应、事件广播。

## 7. 配置、部署与监控

### 7.1 配置文件更新
- **目标**：统一配置训练与策略运行参数。
- **文件**：
  - 更新 `config/optimizer_service.yml`、`config/strategy_service.yml`，新增：
    - `model_storage_root`
    - `trend_model_default_hyperparams`
    - `training_job_concurrency`
    - `trend_strategy_risk_limits`
- **实现要点**：
  - 在对应 `Settings` 类中解析新字段。
  - 支持环境变量覆盖。
- **测试**：
  - `tests/config/test_optimizer_settings.py` 等新增测试验证默认值、覆盖逻辑。

### 7.2 容器与部署脚本
- **目标**：确保训练/推理容器具备依赖与卷挂载。
- **文件**：
  - 更新 `docker-compose.yml`（如存在）挂载 `data/` 卷，暴露训练任务端口。
  - 在 `docker/strategy/Dockerfile` 安装 PyTorch 推理依赖。
- **实现要点**：
  - 若需要 GPU，添加 `--gpus all` 配置；否则确保 CPU 版本性能满足。
  - 添加健康检查脚本，检测训练进度卡死或模型加载失败。
- **测试**：
  - 本地运行 `docker-compose up optimizer strategy` 验证服务启动。
  - 健康检查脚本单元测试（若脚本化）。

### 7.3 监控与日志
- **目标**：对训练/推理增加指标与日志。
- **文件**：
  - 在 `Trainer`、`TrendProbabilityStrategy` 中添加结构化日志。
  - 若使用 Prometheus，在 `metrics` 模块注册新指标（训练耗时、推理延迟、不确定度阈值触发次数）。
- **测试**：
  - 使用 `tests/metrics/test_trend_metrics.py` 验证指标注册与采集。
  - 检查日志格式符合平台约定。

## 8. 文档与知识转移

### 8.1 开发文档维护
- **目标**：确保开发成果可追踪。
- **文件**：
  - 更新 `docs/ai_predicting_model/development_plan.md`（本文）随进度标注完成状态。
  - 编写 `docs/ai_predicting_model/training_pipeline.md` 描述训练参数样例、运行命令。
  - 更新 `README.md`、`docs/strategy/` 相关文档，说明新策略与 API。
- **测试**：
  - 无自动测试，进行文档审阅。

### 8.2 与前端协同
- **目标**：使 UI 展示训练进度、模型列表。
- **文件**：
  - 输出 API 契约（OpenAPI schema），供前端开发。
  - 提供示例请求/响应 JSON。
- **测试**：
  - 与前端联调记录验证结果。

## 9. 最终验收清单

1. 单元测试：`pytest tests/ai_predicting_model tests/optimizer_service tests/strategy -k "trend"`。
2. 集成测试：运行端到端脚本，模拟数据→训练→注册→部署→策略回放。
3. 文档：确认开发计划、训练管线、API 文档完成并归档。
4. 监控：Prometheus/Grafana 看板上线，训练/推理日志接入集中日志平台。
5. 运维：容器镜像更新，CI/CD 流程新增训练任务流水线，支持模型文件制品管理。

通过上述步骤，开发团队可按阶段实施并跟踪每个模块的完成情况，确保趋势概率预测策略系统顺利交付上线。
