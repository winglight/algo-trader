# AI Model Ops 与 News Service 集成与使用指南

本文档详细说明如何准备数据、训练模型、评估效果以及使用 MLflow 查看实验结果。

> 注意：本文档已迁移到 `docs/ai/ai_news_ops_playbook.md`。请以 Playbook 为准。

---

## 0. 环境准备

确保已安装所有必要的依赖项。可以使用 `requirements/ai_news_requirements.txt` 安装：

```bash
pip install -r requirements/ai_news_requirements.txt
conda install -y pytorch torchvision torchaudio pytorch-cuda=12.4 -c pytorch -c nvidia
```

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
*   训练命令只按 `symbol + interval + split` 匹配缓存分片；若未找到或匹配到多个，会直接报错提示清理或重建。
*   `lookback` 仅影响分片生成时的窗口长度，用于缓存元数据展示；它与训练命令中的 `--rows` 无关。

---

## 2. 模型训练 (Model Training)

准备好数据集后，使用 CLI 脚本启动训练任务。

### 2.1 启动训练
运行以下命令（确保 `--symbol` 与 `--timeframe` 与已缓存分片完全一致）：

```bash
python scripts/ai/train_trend_model.py train \
  --model tft \
  --symbol MNQ \
  --timeframe 1m \
  --rows 1000
```

`--rows` 仅用于合成数据调试，与 Dataset Workbench 的 `lookback` 不是同一个字段；使用缓存分片训练时可以保持默认值。

**可用参数列表（CLI）**
- `--model`：模型标识（见下方“支持的模型标识”）
- `--config`：显式指定配置文件路径（YAML）
- `--symbol`：训练交易对（默认 `BTC-USDT`）
- `--timeframe`：时间粒度（默认 `1m`）
- `--rows`：合成数据行数（仅当无缓存分片时生效，默认 256）
- `--job-id`：可选复用的任务 ID
- `--output-dir`：训练摘要输出目录（默认 `training_summaries`）
- `--use-ai-model-ops`：提交到运行中的 AI Model Ops 服务
- `--api-url`：AI Model Ops 训练入口（默认 `http://localhost:8000/ai-model-ops/train_jobs`）
- `--dry-run`：只打印最终 payload，不执行训练

**支持的模型标识**
- 由配置文件定义：`config/models/model_catalog.yaml`
- 当前主要可用标识（示例）：`tft`, `patchtst`, `nhits`, `deeplob`, `informer`, `autoformer`, `lightgbm`, `finrl`
- 若需确认某模型是否可用，可先查看 `model_catalog.yaml` 或使用 `--dry-run`

**模型配置参数来源**
- 每个模型的超参数由对应的配置类定义（可在自定义 YAML 中通过 `model_parameters.*` 传入）：
  - `tft` → `TFTConfig`（[tft.py](file:///home/chy/work/algo-trader/src/ai/timeseries/tft.py)）
  - `patchtst` → `PatchTSTConfig`（[patchtst.py](file:///home/chy/work/algo-trader/src/ai/timeseries/patchtst.py)）
  - `nhits` → `NHitsConfig`（[nhits.py](file:///home/chy/work/algo-trader/src/ai/timeseries/nhits.py)）
  - `autoformer` → `AutoformerConfig`（[autoformer.py](file:///home/chy/work/algo-trader/src/ai/finance_models/autoformer.py)）
  - `informer` → `InformerConfig`（[informer.py](file:///home/chy/work/algo-trader/src/ai/finance_models/informer.py)）
  - `lightgbm` → `LightGBMConfig`（[lightgbm_model.py](file:///home/chy/work/algo-trader/src/ai/finance_models/lightgbm_model.py)）
  - 趋势概率训练循环参数：`TrainingLoopConfig`（[config.py](file:///home/chy/work/algo-trader/src/ai/trend_probability/models/config.py)）

**模型清单（timeframe / 数据 / 输出）**
统一输出封装为 `PredictionResult`：
`{ model, predictions[], probabilities?, confidence?, artifacts{config, metrics,...} }`
（定义见 [trainer.py](file:///home/chy/work/algo-trader/src/ai/training/trainer.py#L28-L51)）

| 模型标识 | 支持 timeframes | 需要的数据与格式 | 输出格式 | 特色 | 备注 |
| --- | --- | --- | --- | --- | --- |
| tft | 1m, 5m, 15m, 30m, 1h | `ohlcv_enriched` / `ohlcv_standard`：OHLCV + 技术指标 + 日历 | 回归预测 `predictions[]` + 指标 `metrics` | 多步预测、注意力解释 | 需稳定日历/节假日特征 |
| patchtst | 1m, 5m, 15m, 30m, 1h | `ohlcv_enriched`：OHLCV + 技术指标 | 回归预测 `predictions[]` + 指标 `metrics` | 长序列建模 | 建议正则化/归一化 |
| nhits | 1m, 5m, 15m, 30m, 1h | `ohlcv_standard`：基础 OHLCV | 回归预测 `predictions[]` + 指标 `metrics` | 轻量、低延迟 | 建议差分与标准化 |
| informer | 1m, 5m, 15m, 30m, 1h | `ohlcv_enriched`：OHLCV + 技术指标 | 回归预测 `predictions[]` + 指标 `metrics` | 概率预测、长序列 | 建议 warmup |
| autoformer | 1m, 5m, 15m, 30m, 1h | `ohlcv_enriched` / `ohlcv_standard` | 回归预测 `predictions[]` + 指标 `metrics` | 时序分解 | 对数据质量敏感 |
| deeplob | 1m, 30s, 10s | `lob_depth_snapshot`：N 层盘口深度快照 | 分类 `probabilities[]` + 指标 `metrics` | 高频、微观价格 | 需去噪对齐撮合时间 |
| lightgbm | 1m, 5m, 15m, 30m, 1h | `feature_window_aggregator` / `ohlcv_enriched`：窗口化特征表或扩展 OHLCV | 回归/分类 `predictions[]` + 重要性 | 可解释、特征重要性 | 建议做特征筛选 |
| finrl | 1h, 4h, 1d | `rl_market_environment`：单资产交易环境 | 策略输出（policy）+ 评估指标 | 风险约束、组合优化 | 需配置成本/奖励 |
| apex_dqn | 5m, 15m | `rl_multi_asset_environment`：多资产环境 | 策略输出（policy）+ 评估指标 | 分布式、离策略 | 需要回放缓冲区 |
| elegantrl | 15m, 1h | `rl_market_environment` / `rl_multi_asset_environment` | 策略输出（policy）+ 评估指标 | Actor-Critic | 建议 reward shaping |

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
1.  **Metrics**: 训练/评估指标（如 `mse`, `mae`, `accuracy`, `policy_score` 等，视模型而定）。
2.  **Artifacts**: 可复用的模型与预处理产物，默认输出在：
    - `data/artifacts/<job_id>/trend_probability/`
    - 典型文件：`bnn_weights.pt`, `rl_weights.pt`, `preprocessor.json`, `feature_config.json`, `artifact_manifest.json`
3.  **Summary**: 训练摘要 JSON，默认输出在：
    - `training_summaries/training_summary_<job_id>.json`
    - 主要字段：`evaluation_metrics`, `registered_model.version`, `registered_model.artifact_path`, `log_path`
4.  **Version**: 注册到 MLflow 的模型版本号（如 `v1`），可用于推理服务加载

**推理输出结构（线上/接口）**
- 返回字段示例：`probabilities`, `posterior_mean`, `posterior_std`, `policy_score`, `summary`, `metadata`
- 对应响应结构见：[ai_model_ops.py](file:///home/chy/work/algo-trader/src/server/routes/ai_model_ops.py#L96-L107)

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
如果你是在本地直接运行 Python 脚本，确保 MLflow 已安装并在当前环境中可用：
```bash
python -m pip install mlflow
```
然后启动本地 MLflow：
```bash
mlflow ui --port 5000 --backend-store-uri sqlite:///mlflow/mlflow.db --default-artifact-root ./mlflow/artifacts
```
如果提示 `mlflow: command not found`，通常是未安装或未激活虚拟环境导致。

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
