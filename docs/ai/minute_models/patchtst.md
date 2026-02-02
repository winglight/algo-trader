# PatchTST 分钟级模型 Runbook

本 Runbook 描述 `minute_models` 流水线中 PatchTST 阶段的全流程操作要点，帮助模型、平台与运维团队协同完成上线准备。

## 环境准备
- Python 3.10+，推荐启用虚拟环境并执行 `pip install -r requirements.txt` 作为基础依赖。
- 执行 `python scripts/env/generate_ai_model_ops_env.py --check --overwrite` 生成最新的硬件与服务诊断结果，确认 GPU / CUDA 状态与 Redis、消息队列等服务可达。
- 训练脚本会在 `logs/`、`training_summaries/`、`artifacts/` 下创建文件，运行前请确保具备写入权限。

## 依赖下载
```bash
./scripts/ai/bootstrap_models.sh --models patchtst --report config/env_check_report.json
```
脚本会安装 `requirements/models/patchtst.txt` 中声明的 `torch`, `pytorch-lightning`, `einops`, `pandas`, `numpy`, `scikit-learn` 等库。若需要指定专用镜像源，可追加 `--pip-extra-index-url`，或通过 `--conda-env` 指定 Conda 环境执行安装。

## 配置项说明
PatchTST 使用 `config/models/patchtst.yaml` 控制线性代理推理：
```yaml
multiplier: 0.8
bias: 0.0
confidence: 0.85
```
该配置用于在未覆盖自定义阶段时回退到基类实现。若需要启用真实 PatchTST 配置，可在自定义 YAML 中新增 `model_parameters.patch_length`、`encoder_length`、`prediction_length` 等字段，对应 `src/ai/timeseries/patchtst.py` 的 `PatchTSTConfig`。

## 数据准备
- 默认数据键为 `common`，由 `DatasetManager` 提供连续的分钟级价格序列；也可在 payload 中通过 `data.patchtst` 覆盖。
- 建议复用 TFT Runbook 中的数据生成脚本或导入真实分钟级收盘价列表，确保序列长度至少满足 `encoder_length + prediction_length`（默认 40）。
- 在训练前执行数据校验：
  ```bash
  python scripts/ai/validate_trend_datasets.py --baseline data/trend/baseline --candidate data/trend/candidate --mode table --interval 1m
  ```
  通过后再触发训练，避免因字段缺失导致阶段报错。

## 训练命令
```bash
python scripts/ai/train_trend_model.py train \
  --model patchtst \
  --config config/models/patchtst.yaml \
  --rows 640 \
  --job-id patchtst-local
```
- 默认会调用 `PatchTSTStage`，并将 `PatchTSTConfig` 写入产物。
- 日志路径：`logs/training/patchtst-local.log`；训练摘要：`training_summaries/training_summary_patchtst-local.json`。
- 若需仅审阅 payload，可追加 `--dry-run`。

## 调优策略
- 修改配置中的 `multiplier`、`bias` 仅影响线性回退模式；要提升真实表现，应在自定义配置里覆盖 `patch_length`、`stride`、`encoder_length` 等参数。
- 在数据较少时，可减小 `encoder_length` 或提高 `stride`，防止 `_build_windows` 因序列过短抛出异常。
- `PatchTSTConfig.learning_rate` 映射到回归解的正则强度，可在 `0.0005~0.005` 范围微调稳定性。

## 评估指标
- 训练完成后，`artifacts['patchtst']['artifacts']['metrics']` 返回 `mse`、`mae`，可通过 `jq '.artifacts.patchtst.artifacts.metrics' training_summaries/...` 检查。
- 若接入组合/评估阶段，`training_summary_patchtst-local.json` 会额外记录注册表版本、风控指标与产物路径。

## 上线与回滚步骤
1. 确认 `artifacts/registry` 下生成新的 PatchTST 版本（例如 `patchtst-v3.json`）。
2. 部署：
   ```bash
   python scripts/deploy/deploy_registry_version.py --version patchtst-v3 --target-env staging --notes "promote patchtst-local"
   ```
3. 回滚：指定旧版本号重新执行部署脚本，并在 `--notes` 标注原因（如 `--notes "rollback patchtst-v2 stability"`）。

## 常见问题
- **缺少模型数据**：若 `data.patchtst` 与 `data.common` 均不存在，将抛出 `KeyError`。请在训练 payload 或数据缓存中确认键名。
- **序列长度不足**：`train_patchtst_model` 要求序列长度 ≥ `encoder_length + prediction_length`。可通过 `--rows` 参数快速生成更长的合成数据。
- **依赖安装失败**：当某些 PyPI 源不可达时，使用公司内部镜像并传递 `--pip-extra-index-url`。安装完成后脚本会重放 `config/env_check_report.json` 中的缺失模块提示，便于人工确认。
