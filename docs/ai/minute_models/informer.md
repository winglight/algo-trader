# Informer 分钟级模型 Runbook

该文档用于指导 Informer 模型在分钟级趋势流水线中的落地，覆盖准备、训练、评估与部署全流程。

## 环境准备
- Python 3.10+；建议使用虚拟环境并安装基础依赖：`pip install -r requirements.txt`。
- 执行 `python scripts/env/generate_ai_model_ops_env.py --check` 收集 GPU、驱动、服务依赖状态，为可能的性能调优提供参考。
- 确保 `data/`, `logs/`, `artifacts/`, `training_summaries/` 目录可写。

## 依赖下载
```bash
./scripts/ai/bootstrap_models.sh --models informer --report config/env_check_report.json
```
脚本会安装 `torch`, `pytorch-lightning`, `pandas`, `numpy`, `scikit-learn` 等 Informer 所需依赖。若需额外的已知协变量处理，可在安装完成后根据报告补充自定义库。

## 配置项说明
默认配置位于 `config/models/informer.yaml`：
```yaml
multiplier: 0.9
bias: 0.05
confidence: 0.82
```
- 该配置提供基础缩放与置信度，用于无扩展参数时的兼容模式。
- 若需调整真实模型行为，可在自定义配置文件中引入 `model_parameters.lookback`、`forecast_horizon`、`regularisation` 等键，映射至 `src/ai/finance_models/informer.py` 的 `InformerConfig`。

## 数据准备
- `InformerStage` 期望的数据结构包含 `series`, `targets`, 可选 `known_covariates`：
  ```json
  {
    "series": [[price, volume, ...], ...],
    "targets": [close_price, ...],
    "known_covariates": [[sentiment, regime], ...]
  }
  ```
- 默认从 `data.informer` 或 `data.<dataset_key>` 读取，如未提供将触发 `KeyError`。
- 可使用 `scripts/ai/validate_trend_datasets.py` 对分钟级表格进行一致性校验，并基于校验后的数据构造所需矩阵。

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model informer \
  --config config/models/informer.yaml \
  --rows 720 \
  --job-id informer-local
```
- 训练日志：`logs/training/informer-local.log`。
- 训练摘要：`training_summaries/training_summary_informer-local.json`。
- 若仅需确认 payload，可追加 `--dry-run`。

## 调优策略
- 通过自定义配置中的 `model_parameters.lookback` 与 `forecast_horizon` 控制窗口长度与预测步数；较长的 `lookback` 可提升注意力稳定性，但也会增加矩阵求解开销。
- `regularisation` 映射为岭回归正则项，建议在 `1e-4~1e-2` 间调优以抑制过拟合。
- 当启用 `known_covariates` 时，需保证协变量与训练窗口数一致，可在数据准备阶段对齐时间步。

## 评估指标
- `artifacts['informer']['artifacts']['metrics']` 提供 `mse`、`mae`，`artifacts['informer']['artifacts']['attention']` 可用于解释注意力分布。
- 训练摘要中的 `registered_model.metrics` 展示组合或评估阶段计算出的风控指标，部署前需确认已达标。

## 上线与回滚步骤
1. 在 `artifacts/registry` 中确认生成的新版本号（例如 `informer-v4.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version informer-v4 --target-env staging --notes "promote informer-local"
   ```
3. 回滚：重新部署旧版本号，并在 `--notes` 标注回滚原因，方便审计追踪。

## 常见问题
- **数据结构错误**：若日志出现 `Informer dataset must be a mapping`，请检查 payload 是否传入了字典结构，并确保 `series` / `targets` 键存在。
- **样本数不足**：`train_informer_model` 需要 `lookback + forecast_horizon` 至少与序列长度相等，可通过增大 `--rows` 或缩小配置参数解决。
- **注意力向量异常**：当 `attention` 出现 NaN 时，通常是输入特征存在全零列或协变量维度与样本数不匹配，需重新生成数据矩阵。
