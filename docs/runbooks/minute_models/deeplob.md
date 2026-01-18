# DeepLOB 分钟级模型 Runbook

本 Runbook 用于指导 DeepLOB 模型在分钟级行情流水线中的部署与运维，聚焦盘口张量输入、训练命令与回滚流程。

## 环境准备
- Python 3.10+，建议在虚拟环境中运行：`python -m venv .venv && source .venv/bin/activate`。
- 执行 `python scripts/env/generate_ai_model_ops_env.py --check` 校验 GPU、CUDA、Redis 等依赖状态，结果写入 `config/env_check_report.json`。
- DeepLOB 阶段会在 `logs/`, `training_summaries/`, `artifacts/` 中写入产物，需提前确保可写权限及磁盘空间。

## 依赖下载
```bash
./scripts/ai/bootstrap_models.sh --models deeplob --report config/env_check_report.json
```
脚本将安装 `requirements/models/deeplob.txt` 中的 `torch`, `pandas`, `numpy`, `scikit-learn` 等依赖。若需 GPU 加速，可确保 CUDA 对应的 PyTorch 版本已安装；脚本会在结束时提示缺失模块。

## 配置项说明
默认配置 `config/models/deeplob.yaml`：
```yaml
multiplier: 1.5
bias: 0.0
confidence: 0.75
dataset_key: lob
```
- `dataset_key` 指向盘口张量缓存的键名；若数据存放在其他位置，可在自定义 YAML 中覆盖该字段。
- 若需调整真实模型参数，可额外定义 `model_parameters.num_classes`、`regularisation`、`target_class` 等键，对应 `src/ai/finance_models/deeplob.py` 的 `DeepLOBConfig`。

## 数据准备
- `DeepLOBStage` 期望数据结构如下：
  ```json
  {
    "lob_tensor": [[[[...]]]],
    "labels": [0, 2, ...],
    "context_features": [[imbalance, spread, ...]]
  }
  ```
  其中 `lob_tensor` 为 `[samples, channels, depth, time]` 四维张量。
- 默认从 `data.lob` 或 `data.deeplob` 读取；若缺少则触发 `KeyError`。
- 在构建张量前，可借助 `DatasetManager` 与数据校验脚本确保行情与标签对齐，避免 `_validate_inputs` 因维度不符报错。

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model deeplob \
  --config config/models/deeplob.yaml \
  --rows 256 \
  --job-id deeplob-local
```
- 日志路径：`logs/training/deeplob-local.log`。
- 训练摘要：`training_summaries/training_summary_deeplob-local.json`。
- 需要 Dry-run 时可追加 `--dry-run`，以验证 payload 结构。

## 调优策略
- 通过自定义配置中的 `model_parameters.num_classes`、`target_class` 调整分类粒度与目标类别；`min_probability` 可防止极端情况下概率为零。
- `regularisation` 控制岭回归强度，默认 `1e-3`，可根据样本数与噪声水平在 `1e-4~1e-2` 之间微调。
- 若希望引入盘口上下文，可在数据中提供 `context_features`，其列数应与配置中假设的辅助特征一致。

## 评估指标
- `artifacts['deeplob']['artifacts']['metrics']` 提供 `accuracy`、`precision`、`recall`、`f1` 等分类指标；`probabilities` 字段给出上行概率序列。
- 训练摘要记录的 `registered_model.metrics` 需满足风险门槛（如最大回撤限制），上线前必须完成评审。

## 上线与回滚步骤
1. 确认 `artifacts/registry` 下生成新的 DeepLOB 版本（如 `deeplob-v1.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version deeplob-v1 --target-env staging --notes "promote deeplob-local"
   ```
3. 回滚：选择上一版本重新执行部署命令，在 `--notes` 中记录回滚原因，日志将附加至 `logs/deployments.log`。

## 常见问题
- **张量维度错误**：`_validate_inputs` 要求 `lob_tensor` 为四维，若使用 numpy 数组请确保 `shape` 正确；必要时可 `np.expand_dims` 补齐。
- **概率全为零**：当 `min_probability` 过低时可能因数值下溢导致，建议保持默认值或稍作提升。
- **上下文特征不匹配**：若 `context_features` 行数与 `lob_tensor` 样本数不同会抛出异常，请在数据生成阶段同步长度。
