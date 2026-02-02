# 分钟级趋势模型 Playbook

本手册汇总 `minute_models` 流水线的关键操作、依赖安装、数据校验与故障排查入口，并索引各模型的详细 Runbook，帮助数据科学、平台与运维团队快速完成分钟级模型的评审与上线。

## Runbook 索引
| 模型 | 数据键 / 结构摘要 | 训练命令示例 | Runbook |
| --- | --- | --- | --- |
| Temporal Fusion Transformer (TFT) | `data.common` → 序列 (float list) | `python scripts/ai/train_trend_model.py train --model tft --config config/models/minute_tft.yaml --rows 512 --job-id tft-local` | [文档](runbooks/minute_models/tft.md) |
| PatchTST | `data.patchtst` / `data.common` → 序列 | `python scripts/ai/train_trend_model.py train --model patchtst --config config/models/patchtst.yaml --rows 640 --job-id patchtst-local` | [文档](runbooks/minute_models/patchtst.md) |
| N-HiTS | `data.nhits` / `data.common` → 序列 | `python scripts/ai/train_trend_model.py train --model nhits --config config/models/nhits.yaml --rows 512 --job-id nhits-local` | [文档](runbooks/minute_models/nhits.md) |
| Informer | `data.informer.series/targets/(known_covariates)` → 矩阵/向量 | `python scripts/ai/train_trend_model.py train --model informer --config config/models/informer.yaml --rows 720 --job-id informer-local` | [文档](runbooks/minute_models/informer.md) |
| Autoformer | `data.autoformer.series/targets` → 矩阵/向量 | `python scripts/ai/train_trend_model.py train --model autoformer --config config/models/autoformer.yaml --rows 720 --job-id autoformer-local` | [文档](runbooks/minute_models/autoformer.md) |
| DeepLOB | `data.lob.lob_tensor/labels/context_features` → 4D 张量 | `python scripts/ai/train_trend_model.py train --model deeplob --config config/models/deeplob.yaml --rows 256 --job-id deeplob-local` | [文档](runbooks/minute_models/deeplob.md) |
| LightGBM | `data.lightgbm.features/labels/feature_names` → 表格 | `python scripts/ai/train_trend_model.py train --model lightgbm --config config/models/lightgbm.yaml --rows 512 --job-id lightgbm-local` | [文档](runbooks/minute_models/lightgbm.md) |

> **提示**：所有命令均支持追加 `--dry-run` 输出 payload 供评审。

## 依赖安装与环境校验
1. 执行依赖安装脚本：
   ```bash
   ./scripts/ai/bootstrap_models.sh --models tft,patchtst,nhits,informer,lightgbm,deeplob --report config/env_check_report.json
   ```
   - 脚本会按模型读取 `requirements/models/*.txt`，自动排序去重后安装。
   - 如需替换源或指定 Conda 环境，可追加 `--pip-extra-index-url <mirror>` 或 `--conda-env <env-name>`。
2. 生成环境巡检报告：
   ```bash
   python scripts/env/generate_ai_model_ops_env.py --check --overwrite
   ```
   - 报告保存在 `config/env_check_report.json`，`bootstrap_models.sh` 会据此提示缺失驱动、GPU 或三方服务。
   - 巡检输出用于跨职能评审，确认训练节点满足 GPU、存储及网络要求。

## 数据校验流程
- 使用仓库提供的校验脚本对比基准与候选分钟级行情：
  ```bash
  python scripts/ai/validate_trend_datasets.py \
    --baseline data/trend/baseline \
    --candidate data/trend/candidate \
    --mode table --interval 1m
  ```
- 推荐在运行任何训练命令前执行一次，校验结果会写入 `validation_report.json`，其中 `status` 字段需全部为 `passed`。
- 若缺少样例数据，可运行以下脚本快速生成 `train.json`、`validation.json`：
  ```bash
  python - <<'PY'
  import json
  from pathlib import Path

  base = Path("data/trend/baseline")
  candidate = Path("data/trend/candidate")
  base.mkdir(parents=True, exist_ok=True)
  candidate.mkdir(parents=True, exist_ok=True)

  for target in (base, candidate):
      for split in ("train", "validation"):
          rows = []
          price = 100.0
          for minute in range(64):
              drift = 0.12 if minute % 2 == 0 else -0.06
              open_price = price
              close_price = price + drift
              rows.append(
                  {
                      "open": round(open_price, 6),
                      "high": round(max(open_price, close_price) + 0.15, 6),
                      "low": round(min(open_price, close_price) - 0.15, 6),
                      "close": round(close_price, 6),
                      "volume": round(1000 + minute * 4, 6),
                      "timestamp": 1_700_000_000 + minute * 60,
                  }
              )
              price = close_price
          (target / f"{split}.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
  PY
  ```

## 流程概览
`pipelines/minute_models.yaml` 定义的流水线包含五个阶段：
1. **install-dependencies**：调用 `./scripts/ai/bootstrap_models.sh` 安装分钟模型依赖。
2. **environment-check**：运行 `scripts/env/generate_ai_model_ops_env.py --check` 输出 `config/env_check_report.json`。
3. **data-validation**：使用 `scripts/ai/validate_trend_datasets.py` 校验分钟级行情。
4. **train-model**：执行 `scripts/ai/train_trend_model.py train --model minute_tft --config config/models/minute_tft.yaml --rows 512` 完成端到端训练。
5. **deploy**：通过 `scripts/deploy/deploy_registry_version.py --version minute_tft-v1 --target-env staging` 推送版本。

以上步骤可单独执行，CI 在运行 PyTest 前会预置环境与数据校验。

## 运行训练与评估
- 快速体验：
  ```bash
  python scripts/ai/train_trend_model.py train --model minute_tft --config config/models/minute_tft.yaml --rows 256 --dry-run
  ```
- 正式训练：移除 `--dry-run` 后将在 `logs/training/` 写入日志，并于 `training_summaries/` 生成 `training_summary_<job_id>.json`。阶段产物会写入 `artifacts/<model>/<job_id>/metadata.json`。
- 组合与强化学习：若配置 `ensemble.config` 和 `rl`，脚本会自动加载 `config/ensembles/minute_triple.yaml` 并执行 APEX 强化学习，结果同步注册表。

## 质量保障清单
- ✅ `config/env_check_report.json` 中无错误项；GPU 缺失时需在评审中记录运行模式。
- ✅ `validation_report.json` 报告 `status=passed`。
- ✅ `pytest -k minute_models` 全部通过，覆盖管线解析、训练载荷、组合策略与 RL 奖励逻辑。
- ✅ `artifacts/registry` 下存在最新版本文件，且训练摘要中的 `registered_model.metrics` 达到阈值（如 `max_drawdown`、`sharpe_target`）。

## 故障排查入口
- 环境、数据或训练异常可参考《[分钟级模型故障排查](troubleshooting_minute_models.md)》，内含常见报错、日志定位与恢复指南。

## 跨职能评审与更新节奏
- **评审组织**：每周二由数据科学（模型输出）、平台工程（流水线与脚本）、运维（部署与监控）联合评审最新的训练摘要与依赖报告。评审重点包括环境巡检结果、`training_summaries/` 指标以及 Runbook 更新内容。
- **更新记录**：文档更新后需在 Pull Request 中附带评审纪要，合并后将更新时间标注在仓库 `CHANGELOG` 或团队知识库。若运行流程或依赖有重大变更，需在下一次评审会上复盘。
- **同步节奏**：Runbook 与本 Playbook 至少每月复核一次；当 `requirements/models/*.txt`、`config/models/*.yaml` 或流水线脚本发生变更时，应在 24 小时内更新相关文档并通知评审小组。
