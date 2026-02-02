# Autoformer 分钟级模型 Runbook

本 Runbook 汇总 Autoformer 阶段在分钟级趋势流水线中的操作流程，适用于数据科学、平台与运维团队协同执行。

## 环境准备
- 建议在 Python 3.10+ 环境中运行，优先启用虚拟环境：`python -m venv .venv && source .venv/bin/activate`。
- 运行 `python scripts/env/generate_ai_model_ops_env.py --check` 收集硬件、驱动及三方服务状态，便于定位潜在瓶颈。
- 训练脚本会在 `logs/`, `training_summaries/`, `artifacts/` 目录写入产物，需提前确认写权限。

## 依赖下载
Autoformer 与 Informer 共用一套依赖（Torch、Lightning、Numpy 等）。执行：
```bash
./scripts/ai/bootstrap_models.sh --models informer --report config/env_check_report.json
```
当前仓库尚未提供 `requirements/models/autoformer.txt`，脚本会跳过 Autoformer 条目。若需额外安装季节分解或统计库，可在上述命令后手动执行 `pip install statsmodels` 等扩展依赖。

## 配置项说明
默认配置 `config/models/autoformer.yaml`：
```yaml
multiplier: 1.1
bias: 0.0
confidence: 0.78
```
- 该配置在缺省情况下提供缩放回退逻辑。
- 若需启用真实 Autoformer 参数，可在自定义 YAML 中增加 `model_parameters.lookback`、`forecast_horizon`、`seasonal_window`、`regularisation` 等键，对应 `src/ai/finance_models/autoformer.py` 的 `AutoformerConfig`。

## 数据准备
- `AutoformerStage` 期望数据字典包含 `series`（二维矩阵）与 `targets`（一维向量）：
  ```json
  {
    "series": [[price, volume, ...], ...],
    "targets": [close_price, ...]
  }
  ```
- 默认读取 `data.autoformer` 或配置指定的 `dataset_key`；若均不存在会抛出 `KeyError`。
- 确保时间序列长度 ≥ `lookback + forecast_horizon`，并满足 `seasonal_window` 要求，否则 `_decompose_series` 会报错。
- 在准备数据前运行 `scripts/ai/validate_trend_datasets.py --mode table --interval 1m` 确认字段完整。

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model autoformer \
  --config config/models/autoformer.yaml \
  --rows 720 \
  --job-id autoformer-local
```
- 日志输出：`logs/training/autoformer-local.log`。
- 训练摘要：`training_summaries/training_summary_autoformer-local.json`。
- 若需查看 payload 而不执行训练，可添加 `--dry-run`。

## 调优策略
- 在自定义配置中调节 `model_parameters.lookback` 与 `forecast_horizon` 以适配目标预测步长；当数据噪声较大时，可增大 `seasonal_window` 平滑趋势。
- `regularisation` 控制岭回归强度，建议在 `1e-4~5e-3` 范围内微调，以平衡拟合精度与泛化能力。
- 若 `artifacts.metrics.mae` 偏高，可增加输入特征（如加入成交量、波动率）并重新生成 `series` 矩阵。

## 评估指标
- 阶段产物中的 `artifacts['autoformer']['artifacts']['metrics']` 包含 `mse`、`mae`；`seasonal_contribution` 与 `trend_contribution` 便于解释权重分布。
- 训练摘要内的 `registered_model.metrics` 记录组合评估结果，应在上线前核对是否满足风控门槛。

## 上线与回滚步骤
1. 确认 `artifacts/registry` 目录存在新的 Autoformer 版本（如 `autoformer-v2.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version autoformer-v2 --target-env staging --notes "promote autoformer-local"
   ```
3. 回滚：将 `--version` 替换为历史版本号并重新执行命令，在 `--notes` 中记录回滚原因，便于后续审计。

## 常见问题
- **缺少 requirements 文件**：`bootstrap_models.sh` 会打印 `Skipping autoformer`，属于预期行为。请先安装 `informer` 依赖或手动补齐缺失库。
- **数据形状不一致**：若日志显示 `Autoformer dataset must be a mapping` 或 `_decompose_series` 报错，检查 `series` 是否为二维数组以及长度是否满足配置要求。
- **季节分解溢出**：当 `seasonal_window` 大于 `lookback` 时会触发异常，应调整配置或扩展数据长度。
