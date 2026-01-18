# 趋势概率预测策略系统开发计划（重构版）

> 面向开发团队的执行指引。本文依据《趋势概率预测策略系统设计》《新闻情绪分析模块的设计与集成方案》及最新评审结论，将整体工作拆分为三条主干能力线：
> - **AI Model Ops 预测服务线**：负责趋势模型的训练、优化、模型管理以及策略服务侧的推理闭环；
> - **新闻情绪服务线**：独立运行的新闻采集、情绪建模与查询服务，可单独运营；
> - **集成展示与策略线**：负责融合策略、策略服务接入及首页展示。
>
> 为便于跨团队并行协作，文档保持原始的十个阶段结构（阶段 0～阶段 9），每个阶段均列出需求、目标、修改内容、详细设计以及验证/测试要求。遵循本文可在不查阅原设计文档的情况下，完成端到端交付。

---

## 阶段 0：准备与基线校验（预估 1～2 人日）

### 步骤 0.1：仓库基线调研
- **需求**：根据原设计对训练平台与策略服务解耦的要求，动工前必须明确现状依赖与影响范围。
- **目标**：厘清与 Optimizer、策略服务、行情数据的耦合点，为重构提供输入。
- **修改内容**：
  1. 阅读 `README.md`、`docs/strategy/strategy_module.md`，确认策略生命周期与事件总线。
  2. 记录 `src/optimizer_service/` 中现有组件及入口（如 `handle_queue_message`、`OptimizerJobRequest`），标记需要替换的能力。
  3. 梳理 `src/market_data/` 的行情接口（`HistoricalDataProvider`、`OrderbookProvider`），确认可复用范围。
  4. 盘点前端 `frontend/` 中的页面路由，定位“预测模型工作台”“新闻情绪工作台”及首页新组件的挂载点。
- **详细设计**：输出依赖矩阵，标注需替换模块、可复用接口、风险点（如共享 Redis 通道、鉴权方式），为后续阶段提供约束。
- **验证/测试**：执行 `pytest -k "optimizer or strategy"`，确保现有基线稳定。

### 步骤 0.2：依赖与环境规划
- **需求**：补齐模型训练、情绪分析与调度依赖，规划容器镜像，确保三条能力线能独立运行。
- **目标**：完成依赖矩阵与容器镜像规划，输出统一配置文件。
- **修改内容**：
  1. 在 `requirements.txt` 追加：
     ```
     torch==<选型版本>
     pandas>=1.5
     numpy>=1.24
     filterpy>=1.4
     scikit-learn>=1.2
     fastapi>=0.110
     uvicorn[standard]>=0.23
     redis>=5.0
     celery>=5.3
     mlflow>=2.9
     transformers>=4.35
     datasets>=2.14
     ```
  2. 新增 `docker/ai_model_ops/Dockerfile`、`docker/news_service/Dockerfile`，如需 GPU 选用 `nvidia/cuda:<version>-runtime-ubuntuXX.YY` 基础镜像，并安装匹配的 PyTorch。
  3. 在 `config/` 新增 `ai_model_ops.yml`、`news_service.yml`、`integration.yml`，声明存储目录、调度参数、事件主题、默认融合策略。
- **详细设计**：对 GPU/CPU 部署分别给出依赖矩阵，配置文件需附字段说明（类型、默认值、热更新策略）。
- **验证/测试**：
  - `pip install -r requirements.txt`（或 `poetry install`）。
  - 构建两套容器镜像：`docker build -f docker/ai_model_ops/Dockerfile .`、`docker build -f docker/news_service/Dockerfile .`。

---

## 阶段 1：AI Model Ops 服务基础（预估 4～5 人日）

### 步骤 1.1：服务网关与 API 设计
- **需求**：彻底替换 Optimizer 命名空间，建立预测模型独享的训练/优化入口。
- **目标**：提供 `/ai-model-ops` 路由，覆盖训练、超参、模型激活等核心 API。
- **修改内容**：
  - `src/ai_model_ops/__init__.py`
  - `src/ai_model_ops/api.py`
  - `src/ai_model_ops/schemas.py`
  - `src/ai_model_ops/dependencies.py`
  - `config/ai_model_ops.yml`
- **详细设计**：
  1. 以 FastAPI 实现接口：`POST /train_jobs`、`POST /optimize_jobs`、`GET /jobs/{id}`、`POST /models/{model}/{version}/activate`。
  2. `schemas.py` 定义 `TrainingJobRequest`、`HyperParamSpace`、`FusionConfig`、`JobStatusResponse`，字段包含数据区间、特征管线、资源模板、是否启用新闻特征。
  3. `dependencies.py` 注入配置、调度客户端、Model Registry，确保任何入口不再访问旧的 `/optimizer` 逻辑。
  4. API 响应通过事件发布器写入 `ai_model_ops.progress`、`ai_model_ops.result` 频道。
- **验证/测试**：
  - `pytest tests/ai_model_ops/test_api.py`
  - 手动调用 `httpie` 创建任务确认返回 `202 Accepted`。

### 步骤 1.2：任务调度与事件中心
- **需求**：构建与 Optimizer 隔离的调度系统，满足断点续训与超参搜索。
- **目标**：落地 Celery/Redis 调度、事件推送、Checkpoint 管理。
- **修改内容**：
  - `src/ai_model_ops/scheduler/__init__.py`
  - `src/ai_model_ops/scheduler/config.py`
  - `src/ai_model_ops/scheduler/celery_app.py`
  - `src/ai_model_ops/scheduler/tasks.py`
  - `src/ai_model_ops/runtime/training_runner.py`
  - `src/ai_model_ops/runtime/checkpoint.py`
  - `src/ai_model_ops/runtime/event_publisher.py`
  - `scripts/ai/ai_model_ops_worker.py`
- **详细设计**：
  1. `celery_app.py` 定义名为 `ai_model_ops` 的 Celery 实例，使用 Redis，拆分 `train`、`optimize` 队列，配置软超时/并发度。
  2. `tasks.py` 暴露 `run_training_job`、`run_optimize_job`，内部调用 `TrainingRunner` 执行阶段化训练。
  3. `TrainingRunner` 抽象类提供 `execute`、`resume_from_checkpoint`，在 BNN、RL、评估阶段分段上报事件；`CheckpointManager` 负责 `artifacts/<job_id>/`。
  4. `event_publisher.py` 封装 Redis Stream/Kafka 推送，主题统一为 `ai_model_ops.progress/result`。
  5. Worker 启动脚本 `scripts/ai/ai_model_ops_worker.py` 负责读取配置、拉起 Celery worker。
- **验证/测试**：
  - `pytest tests/ai_model_ops/test_scheduler.py`
  - 本地运行 `celery -A src.ai_model_ops.scheduler.celery_app worker -Q train --loglevel=info`，提交演示任务观察事件。

---

## 阶段 2：趋势数据与特征管线（预估 4 人日）

### 步骤 2.1：DatasetManager 与特征组件迁移
- **需求**：延续原方案的 `DatasetManager`、`FeatureExtractor`、`KalmanFilterEngine`，并对接 AI Model Ops。
- **目标**：适配新配置、产物存储、新闻特征占位。
- **修改内容**：
  - `src/ai/trend_probability/data/dataset_manager.py`
  - `src/ai/trend_probability/data/feature_extractor.py`
  - `src/ai/trend_probability/data/kalman.py`
  - `src/ai/trend_probability/data/__init__.py`
- **详细设计**：
  1. 从 `ai_model_ops.yml` 读取数据缓存路径、默认标的、默认 K 线周期（如 1d/1h/15m/5m 等）、序列长度。
  2. `DatasetManager.to_artifact(job_id, split)` 将数据集写入 `artifacts/<job_id>/datasets/`，支持任务隔离。
  3. `FeatureExtractor` 预留 `FusionConfig` 中的新闻特征占位（阶段 2 填充空列）。
  4. `KalmanFilterEngine.attach(event_publisher)`，供实时推理推送置信度曲线。
- **验证/测试**：
  - 更新原有测试路径。
  - 新增 `tests/ai_predicting_model/test_dataset_manager_artifacts.py` 验证 Artifact 输出。

### 步骤 2.2：数据质量与特征验证
- **需求**：确保迁移后的数据管线与原逻辑一致，并兼容新闻特征时间对齐。
- **目标**：提供可复用的数据验证脚本与监控项。
- **修改内容**：
  - `scripts/ai/validate_trend_datasets.py`
  - `docs/ai_predicting_model/data_quality_checklist.md`
- **详细设计**：
  1. 脚本对比迁移前后特征摘要统计（均值、方差、缺失率）。
  2. 预留新闻特征时间戳对齐校验，确保与行情数据同一粒度。
  3. 文档列出异常阈值、告警渠道。
- **验证/测试**：运行 `python scripts/ai/validate_trend_datasets.py --symbols=...`，生成校验报告并比对阈值。

---

## 阶段 3：趋势模型训练与评估（预估 5～6 人日）

### 步骤 3.1：模型组件实现
- **需求**：实现 BNN 与强化学习组合模型，满足新调度系统下的训练需求。
- **目标**：完成模型结构、配置、训练与评估组件。
- **修改内容**：
  - `src/ai/trend_probability/models/bnn.py`
  - `src/ai/trend_probability/models/rl.py`
  - `src/ai/trend_probability/models/config.py`
  - `src/ai/trend_probability/training/trainer.py`
  - `src/ai/trend_probability/training/evaluator.py`
  - `src/ai/trend_probability/registry.py`
  - `scripts/ai/train_trend_model.py`
- **详细设计**：
  1. `Trainer.start_training` 在 `data`、`bnn`、`rl`、`evaluation` 阶段调用 `event_publisher.publish(job_id, stage, metrics)`。
  2. `Evaluator.persist_report` 通过 `ModelRegistry.register_model` 写入指标并返回 `model_version_id`。
  3. `ModelRegistry` 使用 MLflow，配置 `mlflow_tracking_uri`、`model_registry_uri`，支持版本激活与回滚。
  4. `scripts/ai/train_trend_model.py` 支持 `--use-ai-model-ops`，启用时调用 REST API 提交任务。
- **验证/测试**：
  - `pytest tests/ai_model_ops/test_training_runner_integration.py`
  - `pytest tests/ai_predicting_model/test_trainer_components.py`

### 步骤 3.2：训练与超参搜索流程
- **需求**：串联数据加载、模型训练、超参搜索与评估，全流程与调度系统对接。
- **目标**：实现可配置的超参实验与断点续训。
- **修改内容**：
  - `src/ai_model_ops/pipelines/training_pipeline.py`
  - `src/ai_model_ops/pipelines/hyperparam_pipeline.py`
  - `tests/ai_model_ops/test_hyperparam_pipeline.py`
- **详细设计**：
  1. `training_pipeline.py` 调用 `TrainingRunner`，在阶段间自动保存 Checkpoint。
  2. `hyperparam_pipeline.py` 支持网格/Bayesian 搜索，记录最优参数并触发训练。
  3. 事件流中增加 `stage="hyperparam"` 指标，前端实时展示。
- **验证/测试**：
  - 使用假数据运行 `scripts/ai/train_trend_model.py --epochs 1 --use-ai-model-ops` 验证事件顺序。
  - 单元测试覆盖超参搜索分支。

---

## 阶段 4：Model Ops 工作台与部署（预估 4 人日）

### 步骤 4.1：预测模型工作台前端
- **需求**：提供独立页面管理训练任务、查看进度、激活模型，替代原 Optimizer UI 依赖。
- **目标**：构建 `/model-ops` 页面，复用新事件频道。
- **修改内容**：
  - `frontend/src/pages/ModelOpsWorkbench/index.tsx`
  - `frontend/src/pages/ModelOpsWorkbench/JobCreator.tsx`
  - `frontend/src/pages/ModelOpsWorkbench/JobMonitor.tsx`
  - `frontend/src/services/aiModelOps.ts`
  - `frontend/src/router/routes.ts`
- **详细设计**：
  1. `services/aiModelOps.ts` 封装 `createTrainJob`、`fetchJob`、`activateModel`，并通过 WebSocket/Redis Stream 订阅 `ai_model_ops.progress`。
  2. `JobCreator` 表单字段与 `TrainingJobRequest` 对齐，包含新闻子模型选择、资源模板等。
  3. `JobMonitor` 展示阶段进度、指标曲线、日志、模型版本列表，支持激活操作。
  4. 全局菜单新增“预测模型工作台”入口。
- **验证/测试**：
  - `frontend/src/pages/ModelOpsWorkbench/__tests__/JobCreator.test.tsx`
  - `frontend/src/pages/ModelOpsWorkbench/__tests__/JobMonitor.test.tsx`
  - Cypress 场景：创建任务→查看进度→激活模型。

### 步骤 4.2：部署与运维基建
- **需求**：确保 AI Model Ops 可独立部署、监控、回滚。
- **目标**：纳入 CI/CD，提供监控指标与运行手册。
- **修改内容**：
  1. 新增 `docker-compose.ai-model-ops.yml`，包含 FastAPI、Celery、Redis、MLflow。
  2. CI/CD 新增流水线：构建 `algo-trader/ai-model-ops:<tag>`，执行 `pytest tests/ai_model_ops`、`pytest tests/ai_predicting_model -m "not news"`。
  3. 文档 `docs/deployment/ai_model_ops.md` 描述服务拓扑、环境变量、事件主题。
  4. 引入 Prometheus 指标：任务耗时、失败率、GPU 利用率。
- **详细设计**：部署需与策略服务流水线隔离，支持滚动升级与快速回滚。
- **验证/测试**：
  - 使用 `docker-compose.ai-model-ops.yml` 启动服务并提交演示任务。
  - 检查 Prometheus 指标、日志采集是否正常。

---

## 阶段 5：新闻情绪服务后端（预估 5～6 人日）

### 步骤 5.1：服务骨架与数据采集
- **需求**：新闻模块需独立运行、具备数据采集与查询能力。
- **目标**：搭建 FastAPI 服务、采集与推送后台。
- **修改内容**：
  - `src/news_service/__init__.py`
  - `src/news_service/api.py`
  - `src/news_service/schemas.py`
  - `src/news_service/config.py`
  - `src/news_service/background/ingestor.py`
  - `src/news_service/background/publisher.py`
  - `config/news_service.yml`
- **详细设计**：
  1. 路由 `/news-service`：`GET /news`、`POST /news/train_jobs`、`GET /news/models/{version}`。
  2. `ingestor.py` 负责多源采集，使用任务队列写入数据库。
  3. `publisher.py` 将情绪信号推送到 `news_service.signals`（Redis Stream/Kafka）。
  4. 配置项覆盖数据源、抓取频率、缓存策略、默认模型版本。
- **验证/测试**：
  - `pytest tests/news_service/test_api.py`
  - `pytest tests/news_service/test_ingestor.py`

### 步骤 5.2：情绪模型训练管线
- **需求**：新闻服务需具备独立训练、验证、注册能力，并与 AI Model Ops 协作。
- **目标**：实现训练数据构建、模型微调、评估与注册。
- **修改内容**：
  - `src/news_service/training/dataset.py`
  - `src/news_service/training/tokenizer.py`
  - `src/news_service/training/model.py`
  - `src/news_service/training/trainer.py`
  - `src/news_service/training/evaluator.py`
  - `src/news_service/training/registry.py`
  - `scripts/ai/train_news_model.py`
- **详细设计**：
  1. `dataset.py` 基于 `datasets.Dataset` 构建训练集，支持情绪标签、多语言。
  2. `model.py` 使用 Transformers（`bert-base-uncased` 或中文模型）封装 `SentimentModelWrapper`。
  3. `trainer.py` 结合 `Accelerate`、早停、混合精度；训练结果写入 MLflow（独立命名空间）。
  4. 脚本支持 `--standalone` 与 `--submit-to-ai-model-ops` 模式，后者将子模型注册给 AI Model Ops。
  5. 输出指标：准确率、F1、延迟、覆盖率。
- **验证/测试**：
  - `pytest tests/news_service/test_training_pipeline.py`
  - `pytest tests/scripts/test_train_news_model_cli.py`

### 步骤 5.3：推理与缓存层
- **需求**：满足低延迟推理与查询，供策略与前端调用。
- **目标**：提供实时/批量推理接口与缓存策略。
- **修改内容**：
  - `src/news_service/inference/predictor.py`
  - `src/news_service/inference/cache.py`
  - `src/news_service/inference/router.py`
- **详细设计**：
  1. `predictor.py` 加载激活模型，提供 `predict(texts)`，模型输出可为概率值或五级离散评级（5=强烈买入，1=强烈卖出），缓存模型与 Tokenizer。
  2. `cache.py` 结合 Redis/MongoDB，缓存新闻与情绪信号，提供 `get_recent_signals`。
  3. `router.py` 将推理结果写入 `news_service.signals`，并在模型激活时发布 `news_service.model.activated`。
- **验证/测试**：`pytest tests/news_service/test_inference.py` 覆盖缓存命中、事件发布。

---

## 阶段 6：新闻情绪工作台与模型联动（预估 4 人日）

### 步骤 6.1：新闻情绪工作台前端
- **需求**：新闻模块需有独立页面，支持新闻查询、训练监控、模型管理。
- **目标**：交付 `/news-workbench` 页面，实现独立运营。
- **修改内容**：
  - `frontend/src/pages/NewsWorkbench/index.tsx`
  - `frontend/src/pages/NewsWorkbench/NewsSearch.tsx`
  - `frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx`
  - `frontend/src/services/newsService.ts`
  - 路由与导航更新
- **详细设计**：
  1. 页面展示新闻列表、情绪曲线、事件榜单，支持关键词/情绪过滤。
  2. `TrainingDashboard` 订阅 `news_service.progress` 显示训练任务进度、模型版本、灰度开关。
  3. 全局菜单新增“新闻情绪工作台”，可单独访问。
- **验证/测试**：
  - `frontend/src/pages/NewsWorkbench/__tests__/NewsSearch.test.tsx`
  - `frontend/src/pages/NewsWorkbench/__tests__/TrainingDashboard.test.tsx`
  - E2E：新闻检索→训练任务监控→模型激活。

### 步骤 6.2：与 AI Model Ops 的接口对接
- **需求**：将新闻模型作为预测策略的可配置子模型，保持两套服务的独立性又可集成。
- **目标**：实现模型注册、事件同步、融合配置。
- **修改内容**：
  1. 新闻服务训练完成后调用 `POST /ai-model-ops/news-models/register` 上传版本元数据（Embedding 维度、情绪得分取值范围（如 1～5 或 0～1）、延迟）。
  2. AI Model Ops 新增 `news_model_catalog` 表，工作台在创建训练任务时列出可选新闻子模型。
  3. 建立事件桥接：新闻服务发布 `news_service.model.activated`，AI Model Ops 监听并更新 `FusionConfig` 默认值。
  4. 文档 `docs/ai_predicting_model/news_service_integration.md` 记录接口协议。
- **详细设计**：通过消息总线同步模型信息，AI Model Ops 保存延迟等级与有效期，训练任务保存 `fusion_config` 时校验所选子模型版本。
- **验证/测试**：
  - `tests/integration/test_news_model_registration.py`
  - 手动演练：训练→注册→在模型工作台选择新闻子模型→确认配置加载成功。

---

## 阶段 7：融合策略与策略服务集成（预估 5 人日）

### 步骤 7.1：融合策略配置与训练端改造
- **需求**：支持新闻子模型在训练阶段按早期/中期/晚期策略融合。
- **目标**：完善 `FusionStrategy` 与特征注入逻辑。
- **修改内容**：
  - `src/ai_model_ops/schemas.py`
  - `src/ai/trend_probability/data/feature_extractor.py`
  - `src/ai/trend_probability/training/trainer.py`
  - `config/integration.yml`
- **详细设计**：
  1. `FeatureExtractor` 从缓存/信号中获取同一时间窗内的多条新闻，按时间或置信度加权汇总情绪分值，并保留事件标签与模型置信度，与行情特征对齐。
  2. `FusionStrategy` 支持 `early`（特征拼接）、`mid`（门控网络）、`late`（推理期融合）。
  3. 训练任务允许配置融合方式、权重、置信度门限，UI 提供选择。
- **验证/测试**：
  - `tests/ai_predicting_model/test_feature_with_news.py`
  - `tests/ai_model_ops/test_fusion_strategy_config.py`

### 步骤 7.2：策略服务适配
- **需求**：让预测策略作为“特殊策略”在策略服务中运行，支持在实盘交易和离线回测场景中运行，并加载模型仓库与新闻信号。
- **目标**：实现 `PredictiveStrategy` 模板、模型热更新、信号融合。
- **修改内容**：
  - `src/strategies/predictive_strategy.py`
  - `src/strategies/__init__.py`
  - `src/strategies/templates.py`
  - `src/strategy_service/live_strategy_runner.py`
  - `config/strategy_service.yml`
- **详细设计**：
  1. `PredictiveStrategy.on_start` 拉取激活模型版本，初始化 BNN、RL、NewsFusionLayer。
  2. `on_market_event` 更新特征、读取新闻信号，根据融合策略输出概率与置信度，`generate_orders` 产生交易指令。
  3. `live_strategy_runner.py` 订阅 `ai_model_ops.result` 实现热更新；失败时回滚到上一版本。
  4. 配置新增模型仓库路径、新闻信号源、风控参数。
- **验证/测试**：
  - `pytest tests/strategies/test_predictive_strategy.py`
  - `pytest tests/strategy_service/test_live_strategy_runner_predictive.py`
  - 模拟行情+新闻消息流验证热更新与信号融合。

---

## 阶段 8：首页集成与运维保障（预估 4 人日）

### 步骤 8.1：系统首页集成
- **需求**：在首页展示融合模型状态、新闻摘要，并提供跳转入口。
- **目标**：构建 Dashboard 组件聚合三条能力线的数据。
- **修改内容**：
  - `frontend/src/pages/Dashboard/components/ModelFusionCard.tsx`
  - `frontend/src/pages/Dashboard/components/NewsSentimentSummary.tsx`
  - `frontend/src/pages/Dashboard/index.tsx`
  - `frontend/src/services/integration.ts`
  - AI Model Ops 新增 `GET /ai-model-ops/overview`，新闻服务新增 `GET /news/overview`
- **详细设计**：
  1. `ModelFusionCard` 显示激活模型版本、训练时间、主要指标、融合策略、交易信号摘要。
  2. `NewsSentimentSummary` 展示新闻热度、事件榜单、子模型版本，提供跳转到 `/news-workbench`。
  3. 首页聚合两个工作台的快捷入口。
- **验证/测试**：React 组件快照、Cypress 测试页面加载与导航。

### 步骤 8.2：全链路运维与压测
- **需求**：上线前需要完成全链路回归、压测与运维手册。
- **目标**：提供部署演练、监控指标、告警策略。
- **修改内容**：
  1. 集成测试 `tests/integration/test_predictive_strategy_end_to_end.py`，覆盖训练→模型激活→策略执行→首页展示。
  2. 压测脚本：训练服务并行 2～3 个任务、新闻服务高频抓取场景。
  3. 回归：执行 `pytest` 全量、`npm run test -- --watch=false`（或 `pnpm`）。
  4. 部署演练：`docker-compose.integration.yml` 启动 AI Model Ops、新闻服务、策略服务、前端，完整跑通流程。
  5. 运维文档：`docs/runbooks/ai_model_ops.md`、`docs/runbooks/news_service.md`、`docs/runbooks/predictive_strategy.md`。
- **详细设计**：压测指标入 Prometheus，部署演练需形成回滚手册，运维文档描述告警、扩容、灾备策略。
- **验证/测试**：审阅压测报告、演练记录，确保指标达标。

---

## 阶段 9：验收与上线标准（预估 2 人日）

- **需求**：汇总三条能力线的验收条件，确保满足评审要求后方可上线。
- **目标**：输出最终验收清单与签署流程。
- **修改内容**：
  1. 验收清单 `docs/ai_predicting_model/acceptance_checklist.md`，覆盖：
     - AI Model Ops：API 可用、调度稳定、模型注册正常。
     - 新闻服务：新闻查询、训练、推理、信号推送均通过。
     - 策略服务：预测策略运行、热更新、风险控制正常。
     - 首页：展示数据完整、跳转正常。
  2. 交付会议记录模板 `docs/ai_predicting_model/release_notes_template.md`。
- **详细设计**：验收清单需映射回需求编号（服务独立运行、可配置融合、策略壳运行、首页集成、替换 Optimizer 等）。
- **验证/测试**：组织联合验收会议，依据清单逐项确认并归档签字。

---

## 里程碑与交付验收
- **阶段 1～4 验收**：
  - AI Model Ops 服务可独立启动，提供 REST 接口与事件推送。
  - 预测模型工作台完成任务创建、进度展示、模型激活。
  - 训练任务通过自研调度完成端到端训练，写入 Model Registry。
- **阶段 5～6 验收**：
  - 新闻情绪服务支持独立查询新闻、训练模型、推送实时信号。
  - 新闻工作台展示新闻检索、训练/验证指标、模型版本管理。
  - 新闻模型可注册到 AI Model Ops 并作为融合候选配置。
- **阶段 7～8 验收**：
  - 策略服务运行 `PredictiveStrategy` 模板，消费模型结果与新闻信号。
  - 首页 Dashboard 集中展示模型/新闻/融合状态，并可跳转到两个工作台。
  - 压测、部署演练与运维文档完成归档。
- **阶段 9 验收**：
  - 验收清单与发布记录签署完成，允许进入生产上线流程。

---

## 附录：核心事件与接口
- **事件主题**：
  - `ai_model_ops.progress`：`{"job_id", "stage", "metrics", "timestamp"}`
  - `ai_model_ops.result`：`{"job_id", "model_name", "version", "status", "metrics"}`
  - `news_service.signals`：`{"symbol", "sentiment", "confidence", "event_tags", "published_at"}`
  - `news_service.model.activated`：新闻模型激活通知。
- **关键 REST 接口**：
  - `POST /ai-model-ops/train_jobs`
  - `GET /ai-model-ops/jobs/{job_id}`
  - `POST /ai-model-ops/models/{model}/{version}/activate`
  - `GET /ai-model-ops/overview`
  - `POST /ai-model-ops/news-models/register`
  - `GET /news`
  - `POST /news/train_jobs`
  - `GET /news/models/{version}`
  - `GET /news/overview`
- **策略服务订阅**：
  - 订阅 `ai_model_ops.result` 获取最新模型版本。
  - 订阅 `news_service.signals` 获取实时情绪特征。

> 完成以上阶段，即可确保预测模型、新闻模块与策略服务满足新的架构要求：新闻模块独立运行且具备独立页面，预测模型拥有自研训练系统并可配置新闻子模型，策略服务以特殊策略形态运行并在首页完成融合展示。
