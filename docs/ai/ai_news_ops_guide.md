# AI Model Ops 与 News Service 集成与使用指南（替代文档）

> 本文基于当前代码实现整理，覆盖 AI 模型与新闻情绪服务的**训练、优化、上线、推理、反馈**全流程，以及与策略系统的集成方式。可作为替代文档，用于移除 `docs/ai_model_ops`、`docs/ai_predicting_model`、`docs/news_service` 目录。

---

## 1. 系统组成与服务端口

### 核心服务
- **AI Model Ops 服务**：`src.ai_model_ops.main:create_app`，默认端口 `8106`，负责训练、优化、模型注册、数据集与指标管理。对应 `scripts/run/backend.sh` 中的服务映射。
- **News Service 服务**：`src.news_service.main:create_app`，默认端口 `8107`，负责新闻抓取、情绪模型训练与推理、信号输出。
- **API Gateway**：`src.server.application:create_app`，默认端口 `8000`，对外统一暴露 `/ai-model-ops` 与推理接口（如 `/ai-model-ops/infer`）。

### 统一启动方式（开发环境）
使用脚本启动指定服务（可单独启动 AI Model Ops / News / API / Strategy）：
```bash
./scripts/run/backend.sh ai_model_ops --reload
./scripts/run/backend.sh news --reload
./scripts/run/backend.sh api --reload
./scripts/run/backend.sh strategy --reload
```
服务入口与默认端口在 `backend.sh` 中定义。

---

## 2. AI Model Ops 服务功能与流程

### 2.1 核心 API 与调度行为
AI Model Ops 服务入口为 `src/ai_model_ops/api.py`，包含训练/优化、模型管理、数据集缓存、指标输出等 API：
- 训练任务：`POST /ai-model-ops/train_jobs`
- 优化任务：`POST /ai-model-ops/optimize_jobs`
- 模型激活：`POST /ai-model-ops/models/{model}/{version}/activate`
- 数据集缓存与物化：`/ai-model-ops/datasets/*`
- 指标输出：`GET /ai-model-ops/metrics/structured`

> **提示**：当前默认调度器为内存调度器（`InMemoryScheduler`），用于接受任务并发布事件，但不会后台执行训练。真实训练需要通过**本地 CLI 脚本**或接入 Celery 调度器执行（见下文）。

---

### 2.2 推荐模型清单（按当前代码实现）
以下模型均已在当前代码中提供实现或调用路径，可直接用于训练/推理与策略集成：

- **趋势预测主模型（Trend Probability Model）**
  - **BNN 近似模型**：`src.ai.trend_probability.models.bnn.BNNModel`，用于输出趋势概率与后验统计值。
  - **RL 微调策略**：`src.ai.trend_probability.models.rl.RLAgent`，用于在训练阶段生成策略评分。
  - **组合评估器**：`src.ai.trend_probability.training.evaluator.Evaluator`，用于评估并注册模型版本。
- **新闻情绪模型（News Sentiment Model）**
  - 通过 `news_service` 的 `SentimentPredictor` 执行情绪预测，并在缓存中生成信号；支持激活指定模型版本。
- **融合策略（Fusion）**
  - 通过 `FusionConfig` 在训练阶段启用新闻特征，并指定融合策略/权重/置信度阈值。

> **说明**：趋势预测主模型是本系统的核心模型与策略依赖对象；新闻模型作为融合输入影响特征与推理结果。

---

### 2.3 推荐模型安装与配置

#### 2.3.1 依赖安装
在使用推荐模型前，请确保已安装 `ai/news` 服务模块的所有依赖。推荐通过 `requirements/ai_news_requirements.txt` 进行安装：

```bash
pip install -r requirements/ai_news_requirements.txt
```

核心依赖包括：
- `torch`: 用于 BNN 和 RL 模型训练与推理
- `mlflow`: 用于模型注册与版本管理 (TrendModelRegistry)
- `celery`: 用于异步任务调度
- `pyarrow`: 用于数据集管理与缓存

#### 2.3.2 模型初始化与激活
首次使用时，建议先通过 CLI 脚本训练并注册一个初始模型版本，然后通过 API 激活该版本。

1. **训练初始模型**：
   使用 `scripts/ai/train_trend_model.py` 训练一个基础模型：
   ```bash
   python scripts/ai/train_trend_model.py train --model bnn --symbol MNQ --timeframe 1h --rows 1000
   ```
   训练完成后，脚本会输出生成的模型版本号（例如 `v1`）。

2. **启动 AI Model Ops 服务**：
   确保服务已启动（默认端口 8106）：
   ```bash
   uvicorn src.ai_model_ops.main:app --host 0.0.0.0 --port 8106
   ```

3. **激活模型版本**：
   通过 API 激活刚训练的模型版本，使其成为当前服务的主模型：
   ```bash
   curl -X POST http://localhost:8106/ai-model-ops/models/trend_probability/v1/activate \
     -H 'Content-Type: application/json' \
     -d '{"reason": "Initial deployment"}'
   ```

4. **验证当前模型**：
   访问 `/ai-model-ops/models/current` 接口确认模型已激活：
   ```bash
   curl http://localhost:8106/ai-model-ops/models/current
   ```
   预期输出应包含 `active_model` 信息。

---

### 2.4 训练方案对比与推荐

针对金融时间序列预测（如趋势概率模型），主要有两种训练路径：**从头训练（Training from Scratch）** 与 **预训练微调（Pre-training & Fine-tuning）**。

#### 2.4.1 方案对比

| 特性 | 从头训练 (Scratch) | 预训练微调 (Pre-trained) |
| :--- | :--- | :--- |
| **适用场景** | 拥有海量高质量历史数据，且计算资源充足 | 数据量有限，或希望利用通用市场规律加速收敛 |
| **优势** | - 完全适配当前数据分布<br>- 无需担心预训练数据的偏差<br>- 模型结构可完全自定义 | - 收敛速度快<br>- 泛化能力通常更强<br>- 对小样本数据更友好 |
| **劣势** | - 需要大量数据防止过拟合<br>- 训练时间长，收敛慢<br>- 冷启动困难（随机初始化） | - 可能引入预训练数据的领域偏差<br>- 模型结构受限于预训练模型 |
| **典型应用** | 针对特定小众资产或极高频数据的专用模型 | 通用大盘指数模型微调至个股，或历史数据预训练+近期数据微调 |

#### 2.4.2 推荐方案：Warm Start（预训练 + 微调）

**推荐策略**：优先采用 **Pre-trained (Warm Start)** 模式。

1.  **Phase 1: 基础模型预训练 (Pre-training)**
    *   使用主要指数（如 BTC、ETH 或纳指期货）的**长周期历史数据**（如过去 3-5 年）训练一个通用基础模型。
    *   目标：让模型学习市场的基础波动规律、技术形态和宏观趋势特征。
    *   产出：一个具备基础预测能力的 Base Model checkpoint。

2.  **Phase 2: 目标资产微调 (Fine-tuning)**
    *   加载 Base Model 的权重。
    *   使用目标资产（如特定小币种或当前主力合约）的**近期数据**进行微调。
    *   目标：适配特定资产的波动率和近期市场风格。

**操作建议**：
*   初期可直接使用 CLI 脚本进行全量历史数据训练（近似于 Pre-training）。
*   上线后，定期（如每周/每月）基于最新数据进行增量训练（Fine-tuning），保持对市场变化的敏感度。

---

### 2.5 训练任务（趋势预测模型）

#### 2.5.1 训练请求结构
训练请求由 `TrainingJobRequest` 定义，支持：
- `symbol`、`timeframe`、`start_at`、`end_at`
- `features`（启用特征列表）
- `fusion`、`news_model_version` 与 `news_signal_window`（新闻融合训练）
- `synthetic_rows`、`train_records`、`validation_records`（数据来源）

#### 2.5.2 训练流程阶段
训练流程由 `Trainer` 与 `TrainingRunner` 组织，默认包含：
1. `data`（数据准备）
2. `bnn`（BNN 模型训练）
3. `rl`（强化学习微调）
4. `evaluation`（评估与注册）

训练阶段会生成模型 artifact（权重、预处理器、特征配置、manifest），并在评估阶段注册版本。

#### 2.5.3 推荐执行方式（CLI）
`AI Model Ops` 默认调度器不会真正执行训练，因此推荐使用脚本完成训练并生成 artifact 与训练摘要：
```bash
python scripts/ai/train_trend_model.py train 
  --model tft 
  --symbol BTC-USDT 
  --timeframe 1h 
  --rows 512
```
脚本会执行训练管线、落地日志、生成 summary 并输出模型版本信息。

---

### 2.6 优化任务（超参搜索）
优化任务由 `HyperparameterPipeline` 定义，支持搜索空间配置与结果输出：
- `algorithm` + `parameters` 用于定义搜索空间
- 输出 `best_parameters` 与 `best_score`

若要通过 API 触发优化任务，使用：
```bash
curl -X POST http://localhost:8106/ai-model-ops/optimize_jobs 
  -H 'Content-Type: application/json' 
  -d '{
    "search_space": {"algorithm": "grid", "parameters": {"lr": [0.001, 0.01]}},
    "fusion": {"enable_news_features": false}
  }'
```
接口定义见 `ai_model_ops/api.py`。

---

### 2.7 模型注册与激活
评估阶段会注册模型版本，注册逻辑位于 `TrendModelRegistry` 与 `Evaluator`：
- 评估指标与元数据会被写入 registry。
- registry 当前默认使用文件系统 JSON 作为后端。

模型激活使用：
```bash
curl -X POST http://localhost:8106/ai-model-ops/models/trend_probability/<version>/activate 
  -H 'Content-Type: application/json' 
  -d '{"reason": "promote to production"}'
```
激活会在 `result_channel` 和 `activation_channel` 发布事件，供策略系统订阅。

---

### 2.8 推理（预测）
API Gateway 提供推理入口 `/ai-model-ops/infer`，用于加载 artifact 并生成趋势概率预测：
```bash
curl -X POST http://localhost:8000/ai-model-ops/infer 
  -H 'Content-Type: application/json' 
  -d '{"return_rate": 0.001}'
```
推理流程通过 `PredictiveInferenceEngine` 读取模型 artifact（manifest + weights）。

> **注意**：推理引擎依赖 `torch` 来加载权重与运行模型。

---

### 2.9 数据准备与新闻信号融合
训练阶段的数据准备由 `DatasetManager` 完成，支持融合新闻信号并缓存结果：
- `fusion.enable_news_features` 为 `True` 时会刷新新闻信号缓存并传入特征提取器。
- `news_signal_window` 可用于导出指定时间窗口的新闻信号。

---

### 2.10 反馈数据与持续优化
系统支持从策略反馈构建增量数据集：
- `FeedbackDatasetBuilder` 会从数据库中拉取策略反馈并写入 `feedback.jsonl`。
- 用于持续训练时，可读取缓存并拆分训练/验证集。

---

## 3. 端到端示例（以趋势预测主模型为例）

以下以 **Trend Probability Model** 为例，展示完整操作流程（训练 → 评估 → 注册 → 激活 → 推理 → 策略接入）：  

### 3.1 启动服务
```bash
./scripts/run/backend.sh ai_model_ops --reload
./scripts/run/backend.sh news --reload
./scripts/run/backend.sh api --reload
./scripts/run/backend.sh strategy --reload
```

### 3.2 训练模型（CLI）
```bash
python scripts/ai/train_trend_model.py train \
  --model tft \
  --symbol BTC-USDT \
  --timeframe 1h \
  --rows 512
```
训练完成后会生成 artifact（权重、manifest、特征配置）并注册版本号。

### 3.3 激活模型版本
假设训练输出版本为 `trend_probability-v1`：
```bash
curl -X POST http://localhost:8106/ai-model-ops/models/trend_probability/trend_probability-v1/activate \
  -H 'Content-Type: application/json' \
  -d '{"reason": "promote to production"}'
```

### 3.4 推理验证
```bash
curl -X POST http://localhost:8000/ai-model-ops/infer \
  -H 'Content-Type: application/json' \
  -d '{"return_rate": 0.001}'
```
会返回概率预测与后验统计参数。

### 3.5 策略接入
1. Strategy Service 订阅 `ai_model_ops.result` 与 `ai_model_ops.model.activated` 事件。  
2. 收到激活事件后更新 `PredictiveModelRepository`。  
3. 运行 `PredictiveStrategy` 即可基于最新模型版本生成策略信号。  

---

## 4. News Service 服务功能与流程

### 4.1 新闻数据与情绪推理
`News Service` 的核心 API 路由在 `src/news_service/api.py` 与 `src/news_service/inference/router.py` 中：

- 拉取新闻列表：`GET /news`
- 批量推理并发布信号：`POST /news/predict`
- 查看最近信号：`GET /news/signals`
- 导出指定时间窗信号：`GET /news/signals/export`

示例推理：
```bash
curl -X POST http://localhost:8107/news/predict 
  -H 'Content-Type: application/json' 
  -d '{"items": [{"id": "n1", "text": "BTC rallies", "symbols": ["BTC-USDT"], "published_at": "2024-01-01T00:00:00Z"}], "publish": true}'
```

### 4.2 训练与模型管理
- 提交训练任务：`POST /news/train_jobs`（返回训练 job_id）
- 注册模型版本：`POST /news/models/register`
- 激活模型版本：`POST /news/models/{version}/activate`（发布激活事件）

---

## 5. AI 与 News 服务融合方式

### 5.1 新闻模型注册与激活桥接
AI Model Ops 内置 `NewsModelCatalog` 与 `NewsActivationBridge`，用于跟踪新闻模型版本与激活状态。

新闻服务激活模型时，会发布 `news_service.model.activated` 事件；AI Model Ops 通过 bridge 更新当前激活版本。

### 5.2 训练中融合新闻信号
训练请求中传入 `fusion` 与 `news_signal_window` 后，`DatasetManager` 会在 `prepare_split` 阶段拉取新闻信号并生成融合特征。

---

## 6. 与策略系统的集成方法

### 6.1 策略依赖注入与模型更新
策略系统使用 `PredictiveLiveStrategyRunner` 作为桥接器：
- 订阅 `ai_model_ops.result` 事件，接收训练结果并写入本地 `PredictiveModelRepository`；
- 订阅 `ai_model_ops.model.activated` 事件，激活版本并广播到策略运行时。

### 6.2 策略运行时如何使用模型
`PredictiveStrategy` 会从注入的 `PredictiveModelRepository` 获取最新模型状态，结合实时行情与新闻信号生成交易信号。

### 6.3 典型集成步骤
1. 启动 AI Model Ops 与 News Service。
2. 使用训练脚本训练趋势模型并生成版本（或对接真实调度器）。
3. 通过 AI Model Ops 激活模型版本，触发 `ai_model_ops.model.activated`。
4. 启动 Strategy Service，它会订阅激活事件并更新 `PredictiveModelRepository`。

---

## 7. 常见问题与建议

- **训练任务提交后不执行**：当前调度器为 `InMemoryScheduler`，仅记录任务并发布事件，不会启动真实训练。建议使用 CLI 脚本训练或接入 Celery。
- **推理失败：Torch 未安装**：推理依赖 `torch`，需要在运行环境中安装。
- **新闻信号未融合**：确保训练请求中 `fusion.enable_news_features=true` 并提供 `news_signal_window`，否则只会使用行情特征。

---

## 8. 删除旧文档目录的替代说明
本文覆盖以下原始文档的内容范围：
- `docs/ai_model_ops`（AI 模型训练/优化/激活/指标）
- `docs/ai_predicting_model`（趋势预测模型训练与策略集成）
- `docs/news_service`（新闻服务训练/推理/信号输出）

可将上述目录替换为本文档。
