# N-HiTS 分钟级模型 Runbook

本文档指导 N-HiTS 模型在 `minute_models` 流水线中的落地步骤，涵盖环境、依赖、训练、评估及回滚注意事项。

## 环境准备
- 使用 Python 3.10+，推荐在仓库根目录执行 `python -m venv .venv && source .venv/bin/activate` 创建虚拟环境。
- 通过 `python scripts/env/generate_ai_model_ops_env.py --check` 检查 GPU、驱动及 Redis/消息队列等依赖服务，结果保存在 `config/env_check_report.json`。
- 确认 `data/`, `logs/`, `training_summaries/`, `artifacts/` 路径可写，以便阶段写入数据与日志。

## 依赖下载
```bash
./scripts/ai/bootstrap_models.sh --models nhits --report config/env_check_report.json
```
`requirements/models/nhits.txt` 包含 `torch`, `pytorch-lightning`, `statsmodels`, `pandas`, `numpy` 等依赖。若脚本提示缺失模块，可根据报告补齐系统包或在命令后附加内部镜像参数。

## 配置项说明
默认读取 `config/models/nhits.yaml`：
```yaml
multiplier: 1.0
bias: -0.2
confidence: 0.8
```
- 该文件提供基础缩放因子与置信度，用于无自定义参数时的线性回退。
- 若需调度真实模型参数，可在独立 YAML 中增加 `model_parameters.encoder_length`、`prediction_length`、`hidden_size`、`num_blocks` 等键，对应 `src/ai/timeseries/nhits.py` 的 `NHitsConfig`。

## 数据准备
- 默认从 payload 的 `data.common` 读取分钟级收盘价序列，也可显式提供 `data.nhits`。
- 序列长度需 ≥ `encoder_length + prediction_length`（默认 30），不足时可通过 `scripts/ai/train_trend_model.py --rows` 生成更长的合成数据。
- 使用数据校验脚本确认基准与候选数据的一致性：
  ```bash
  python scripts/ai/validate_trend_datasets.py --baseline data/trend/baseline --candidate data/trend/candidate --mode table --interval 1m
  ```

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model nhits \
  --config config/models/nhits.yaml \
  --rows 512 \
  --job-id nhits-local
```
- 运行后日志写入 `logs/training/nhits-local.log`，训练摘要保存在 `training_summaries/training_summary_nhits-local.json`。
- 若仅需确认 payload，可追加 `--dry-run`。

## 调优策略
- `NHitsConfig.encoder_length`、`prediction_length` 控制滑窗与预测步长，可根据交易频率或目标周期调整。
- `hidden_size` 与 `num_blocks` 会影响特征组合能力，数据噪声较大时可适度增大 `hidden_size` 并提高 `learning_rate` 的正则强度（`learning_rate` 实际映射为岭回归正则系数）。
- 当 `metrics.mae` 持续偏高，可尝试增加训练样本数量或对输入序列做归一化，降低多尺度特征差异。

## 评估指标
- 阶段返回的 `artifacts['nhits']['artifacts']['metrics']` 提供 `mse`、`mae`，可利用 `jq` 或 Python 解析。
- 若集成评估阶段，`training_summary_nhits-local.json` 会包含注册表版本及风险指标（如 `max_drawdown`）。

## 上线与回滚步骤
1. 确认 `artifacts/registry` 目录下生成新的 N-HiTS 版本（例如 `nhits-v1.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version nhits-v1 --target-env staging --notes "promote nhits-local"
   ```
3. 回滚：选择历史版本号重新执行上述命令，并记录 `--notes "rollback nhits-v0"` 等说明，日志将写入 `logs/deployments.log`。

## 常见问题
- **KeyError: No dataset available**：检查 payload 中是否包含 `data.common` 或 `data.nhits`，并确保配置未指向不存在的 `dataset_key`。
- **ValueError: series is too short**：提升 `--rows` 或降低配置中的 `encoder_length`、`prediction_length`，保证 `_build_windows` 有足够数据。
- **评估指标为空**：若阶段未写入 `metrics`，检查 `train_nhits_model` 是否抛出异常或被早期阶段终止，可在日志中搜索 `Stage nhits completed` 关键字定位。
