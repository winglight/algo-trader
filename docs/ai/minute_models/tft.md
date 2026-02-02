# Temporal Fusion Transformer (TFT) 分钟级模型 Runbook

本 Runbook 适用于 `minute_models` 流水线中的 TFT 模型阶段，覆盖环境初始化、配置管理、训练流程、评估与上线步骤，供数据科学、平台及运维团队协作执行。

## 环境准备
- Python 3.10 及以上版本，推荐使用 `python -m venv .venv && source .venv/bin/activate` 创建隔离环境。
- GPU 并非必需，但建议在具备 CUDA 驱动的主机上运行 `python scripts/env/generate_ai_model_ops_env.py --check` 收集硬件与服务可达性，报告将写入 `config/env_check_report.json`。
- 确保具备对 `data/`, `logs/`, `artifacts/` 目录的读写权限，训练脚本会在这些路径下写入日志与制品。

## 依赖下载
使用仓库提供的引导脚本安装模型依赖：
```bash
./scripts/ai/bootstrap_models.sh --models tft --report config/env_check_report.json
```
脚本会读取 `requirements/models/tft.txt` 并安装 `torch`, `pytorch-lightning`, `pytorch-forecasting`, `torchmetrics`, `pandas`, `numpy` 等库。若报告中提示缺失 GPU 驱动或三方服务，可在命令后追加 `--conda-env <env>` 或 `--pip-extra-index-url <mirror>` 重试。

## 配置项说明
TFT 默认读取 `config/models/minute_tft.yaml`：
```yaml
name: minute_tft
symbol: BTC-USDT
timeframe: 1m
synthetic_rows: 512
fusion:
  strategy: late
  enable_news_features: true
  news_weight: 0.6
  confidence_threshold: 0.55
rl:
  algorithm: apex
  episodes: 12
ensemble:
  config: minute_triple.yaml
risk:
  metrics:
    max_drawdown: 0.15
    sharpe_target: 1.2
```
- `synthetic_rows` 控制回放生成的分钟 K 线数量（`scripts/ai/train_trend_model.py` 默认 256 行）。
- `fusion` 段配置新闻特征融合模式；`news_weight` 与 `confidence_threshold` 会传递给组合阶段。
- `rl` 指定策略强化学习算法与迭代次数，对 APEX Worker 资源有直接影响。
- `ensemble.config` 关联 `config/ensembles/minute_triple.yaml`，用于组合多个模型输出。
- `risk.metrics` 中的 `max_drawdown`、`sharpe_target` 会写入训练总结，用于部署前的风控校验。

## 数据准备
- 推荐使用 `scripts/ai/validate_trend_datasets.py` 校验 `data/trend/baseline` 与 `data/trend/candidate` 目录的一致性：
  ```bash
  python scripts/ai/validate_trend_datasets.py \
    --baseline data/trend/baseline \
    --candidate data/trend/candidate \
    --mode table --interval 1m
  ```
- 若缺少分钟级样例，可复用《分钟级趋势模型 Playbook》中提供的生成脚本，将 `train.json`、`validation.json` 写入上述目录，以便数据层为 TFT 阶段导出 `TFTFeatureSet`。

## 训练命令
- 本地调试：
  ```bash
  python scripts/ai/train_trend_model.py train \
    --model tft \
    --config config/models/minute_tft.yaml \
    --rows 512 \
    --job-id tft-local \
    --dry-run
  ```
  命令会输出最终 payload 供评审，无实际训练。
- 正式训练：移除 `--dry-run` 后，脚本会在 `logs/training/tft-local.log` 写入阶段日志，并在 `training_summaries/training_summary_tft-local.json` 存储摘要。阶段产物（`artifacts['tft']`）包含 `predictions`、`confidence` 及 `artifacts.metrics`（`mse`、`mae`）。

## 调优策略
- 在 `config/models/minute_tft.yaml` 中调整 `fusion.news_weight`、`rl.episodes` 以平衡新闻信号与策略训练时长。
- 通过在自定义配置文件中覆盖 `model_parameters.encoder_length`、`prediction_length`、`learning_rate`（对应 `src/ai/timeseries/tft.py` 的 `TFTConfig` 字段）控制窗口长度与拟合强度。
- 若 `metrics.mae` 偏高，可增加 `synthetic_rows` 或使用真实分钟数据，以减少滑窗不足导致的拟合偏差。

## 评估指标
- 训练结束后，查看 `training_summaries/training_summary_<job_id>.json` 中的 `registered_model.metrics` 与 `stages['evaluation']` 字段，确认 `max_drawdown`、`sharpe_target` 等风险指标达标。
- `artifacts['tft']['artifacts']['metrics']` 提供 `mse`、`mae`，可通过 `jq '.artifacts.tft.artifacts.metrics' logs/training/tft-local.log` 快速提取。

## 上线与回滚步骤
1. 确认 `artifacts/registry/` 下生成的新版本（例如 `minute_tft-v1.json`）。
2. 执行部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py \
     --version minute_tft-v1 \
     --target-env staging \
     --notes "promote tft-local job"
   ```
   命令会在 `logs/deployments.log` 追加记录。
3. 回滚：重新执行上述命令但指定旧版本号，并在 `--notes` 标记原因，如 `--notes "rollback: restore minute_tft-v0"`。

## 常见问题
- **缺少 GPU 或驱动**：`bootstrap_models.sh` 会在安装后读取 `config/env_check_report.json`，若提示 `No GPU detected` 属于信息项，可继续以 CPU 运行。
- **配置文件未加载**：确保 `--config` 指向实际存在的 YAML；若使用 `--use-ai-model-ops`，需保证服务端同步部署了 `minute_tft.yaml`。
- **数据准备失败**：当 `DatasetManager` 无法生成 `TFTFeatureSet` 时，检查 `data/trend/*` JSON 是否包含 `open/high/low/close/volume/timestamp` 字段，并确保分钟间隔一致。
