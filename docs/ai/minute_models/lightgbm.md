# LightGBM 分钟级模型 Runbook

本 Runbook 提供 LightGBM 模型在分钟级趋势流水线中的执行指引，覆盖依赖、数据准备、训练与部署要点。

## 环境准备
- Python 3.10+，建议使用虚拟环境隔离依赖：`python -m venv .venv && source .venv/bin/activate`。
- 运行 `python scripts/env/generate_ai_model_ops_env.py --check` 确认基础环境与三方服务可用性，结果存储于 `config/env_check_report.json`。
- 确保 `data/`, `logs/`, `training_summaries/`, `artifacts/` 目录可写。

## 依赖下载
```bash
./scripts/ai/bootstrap_models.sh --models lightgbm --report config/env_check_report.json
```
脚本将安装 `requirements/models/lightgbm.txt` 中的 `lightgbm`, `pandas`, `numpy`, `scikit-learn` 等依赖。若在无 GPU 环境下运行，仍可使用 CPU 版本 LightGBM。

## 配置项说明
默认配置 `config/models/lightgbm.yaml`：
```yaml
multiplier: 0.7
bias: 0.15
confidence: 0.88
```
- 该文件用于线性回退模式；在自定义配置中可新增 `model_parameters.learning_rate`、`l2`、`min_gain_to_split` 等键，对应 `src/ai/finance_models/lightgbm_model.py` 的 `LightGBMConfig`。

## 数据准备
- `LightGBMStage` 期望的输入数据：
  ```json
  {
    "features": [[f1, f2, ...], ...],
    "labels": [target1, target2, ...],
    "feature_names": ["returns", "volume", "volatility"]
  }
  ```
- 默认从 `data.lightgbm` 或配置的 `dataset_key` 读取，若缺失将抛出 `KeyError`。
- 建议在生成特征后执行 `scripts/ai/validate_trend_datasets.py --mode table --interval 1m` 以核对基础行情数据，确保特征源正确。

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model lightgbm \
  --config config/models/lightgbm.yaml \
  --rows 512 \
  --job-id lightgbm-local
```
- 训练日志：`logs/training/lightgbm-local.log`。
- 训练摘要：`training_summaries/training_summary_lightgbm-local.json`。
- 如需 Dry-run，可追加 `--dry-run`。

## 调优策略
- 通过自定义配置中的 `model_parameters.learning_rate` 与 `l2` 调整岭回归强度；`l2` 越大，模型越平滑。
- `min_gain_to_split` 可用于过滤低收益特征（代理真实 LightGBM 的分裂增益阈值）。
- 若希望解释特征贡献，可在数据中提供 `feature_names`，训练结束后 `feature_importance` 会按照对应顺序输出。

## 评估指标
- `artifacts['lightgbm']['artifacts']['metrics']` 提供 `rmse`、`mae`；`feature_importance` 字段展示各特征贡献度。
- 训练摘要中的 `registered_model.metrics` 提供组合评估的风险指标，部署前需确认达标。

## 上线与回滚步骤
1. 确认 `artifacts/registry` 生成的新版本（如 `lightgbm-v2.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version lightgbm-v2 --target-env staging --notes "promote lightgbm-local"
   ```
3. 回滚：重新部署旧版本号，`--notes` 标明原因，记录会追加至 `logs/deployments.log`。

## 常见问题
- **特征矩阵维度错误**：若抛出 `features must be a 2D array`，请检查输入是否为二维列表并保证样本数量与 `labels` 一致。
- **缺少特征名**：`feature_names` 可选，但若提供需为序列类型；否则会触发类型检查错误。
- **指标异常或过拟合**：增大 `l2` 或降低 `learning_rate`，并核对输入特征是否经过标准化，避免极端值影响岭回归求解。
