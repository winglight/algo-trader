# AI Model Ops 与 News Service 集成与使用指南

本文档详细说明如何准备数据、训练模型、评估效果以及使用 MLflow 查看实验结果。

---

## 1. 数据集准备 (Dataset Preparation)

在开始训练之前，必须先准备好训练集（Train）、验证集（Validation）和测试集（Test）。系统提供了 **Generate Training Split** 功能来完成此工作。

### 1.1 生成训练分片
进入前端页面的 **Dataset Workbench**，使用 "Generate Training Split" 功能：

1.  **Symbol**: 选择目标交易对（例如 `BTC-USDT`）。
2.  **Interval**: 选择目标时间周期（例如 `5m`, `1h`）。
    *   *注意*：系统会自动从 `1m` K线数据聚合到目标周期。例如，如果选择 `5m`，系统会将底层的 `1m` 数据聚合为 `5m` K线。
3.  **Split Type**: 选择数据集用途。
    *   **Train**: 用于模型参数学习。
    *   **Validation**: 用于训练过程中的超参调整和早停（Early Stopping）。
    *   **Test**: 用于训练结束后评估模型的最终性能（未参与训练的数据）。
4.  **Date Range (Start/End)**: 必须指定明确的起止时间。
    *   **时间处理逻辑**：系统会自动将输入的日期（YYYY-MM-DD）视为 **美股纽约时间 (Eastern Time)** 的全天范围。
        *   Start Date 自动设为当天的 `00:00:00` (New York Time)。
        *   End Date 自动设为当天的 `23:59:59` (New York Time)。
        *   后端会将这些时间统一转换为 **UTC** 格式进行存储和数据查询。
    *   **示例**：若输入 `2024-01-01` 至 `2024-12-31`，则实际涵盖的是纽约时间 2024年全年完整的交易数据。

### 1.2 缓存机制
生成的切片会被缓存到本地（`data/cache/trend/...`）。
*   训练程序会自动检测并加载这些缓存的切片。
*   **关键点**：你必须分别生成 `train`, `validation`, `test` 三种类型的切片，且保证它们的 Symbol 和 Interval 一致。训练脚本会自动扫描这些文件。
*   这就意味着你不需要在训练命令中再次指定时间范围，只需确保 Symbol 和 Interval 一致即可。

---

## 2. 模型训练 (Model Training)

准备好数据集后，使用 CLI 脚本启动训练任务。

### 2.1 启动训练
运行以下命令：

```bash
python scripts/ai/train_trend_model.py train \
  --model tft \
  --symbol BTC-USDT \
  --timeframe 1h \
  --rows 1000  # 此参数在使用缓存切片时会被忽略，但需提供以通过参数校验
```

### 2.2 数据集加载逻辑
训练程序（`Trainer`）按以下优先级加载数据：
1.  **命令行/API 指定的显式数据**（通常用于调试）。
2.  **本地缓存的分片**（推荐）：
    *   自动查找 `DatasetSplit.TRAIN` 作为训练集。
    *   自动查找 `DatasetSplit.VALIDATION` 作为验证集。
    *   自动查找 `DatasetSplit.TEST` 作为测试集。
3.  **合成数据**：如果未找到缓存且未指定数据，将生成随机合成数据（仅用于冒烟测试）。

---

## 3. 模型评估 (Evaluation)

训练完成后，系统会自动进入评估阶段。

### 3.1 评估逻辑
*   如果有 **Test Split**：优先使用测试集进行评估，生成的指标最能代表模型的真实泛化能力。
*   如果无 Test Split：回退使用 **Validation Split** 进行评估（但强烈建议使用 Test Split 以获得客观的性能指标）。
*   评估结果（Accuracy, Loss, Return Rate 等）会被记录到 MLflow 和模型注册表中。

### 3.2 验证模型效果
模型训练的最终输出包括：
1.  **Metrics**: 准确率、分类报告、策略收益率等。
2.  **Artifacts**: 模型权重（`.pt`）、预处理器配置、特征配置。
3.  **Version**: 注册的模型版本号（如 `v1`）。

---

## 4. MLflow 与 结果可视化

系统集成了 MLflow 来追踪实验和模型版本。

### 4.1 启动 MLflow
MLflow 服务通常随 `ai-model-ops` 容器组一起启动。

**方式 A: Docker Compose (推荐)**
```bash
# 确保 mlflow 服务运行
docker compose -f docker/docker-compose.ai-model-ops.yml up -d mlflow
```

**方式 B: 本地开发**
如果你是在本地直接运行 Python 脚本，确保环境变量配置指向 MLflow 服务器，或者在本地启动：
```bash
mlflow ui --port 5000 --backend-store-uri sqlite:///mlflow/mlflow.db --default-artifact-root ./mlflow/artifacts
```

### 4.2 查看结果
1.  打开浏览器访问：`http://localhost:5000`
2.  进入 `trend_probability` 实验。
3.  查看具体的 Run：
    *   **Parameters**: 记录了超参数、融合配置等。
    *   **Metrics**: 查看 `accuracy`, `loss`, `policy_score` (RL得分)。
    *   **Artifacts**: 下载或查看 `model_summary.txt`, `classification_report.json`。

---

## 5. 服务架构与端口说明

### 核心服务
- **AI Model Ops 服务**：端口 `8106`，负责训练调度与模型管理。
- **News Service 服务**：端口 `8107`，负责新闻情绪信号。
- **API Gateway**：端口 `8000`，统一入口。

### 常用命令
```bash
# 启动所有 AI 相关服务
./scripts/run/backend.sh ai_model_ops --reload
./scripts/run/backend.sh news --reload

# 激活模型版本 (上线)
curl -X POST http://localhost:8106/ai-model-ops/models/trend_probability/<version>/activate \
  -H 'Content-Type: application/json' \
  -d '{"reason": "promote to production"}'
```
