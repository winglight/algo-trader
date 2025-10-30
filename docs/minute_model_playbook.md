# 分钟级趋势模型 Playbook

本指南汇总了 `minute_models` 数据管线的核心流程、关键命令以及质量校验步骤，帮助团队在本地或 CI 环境中快速完成分钟级模型的自检与迭代。

## 流程概览

`pipelines/minute_models.yaml` 定义了五个顺序执行的步骤：

1. **install-dependencies**：调用 `./scripts/bootstrap_models.sh` 安装分钟模型所需的依赖。
2. **environment-check**：运行 `scripts/generate_ai_model_ops_env.py --check` 收集硬件、驱动及三方库状态，输出 `config/env_check_report.json`。
3. **data-validation**：使用 `scripts/validate_trend_datasets.py` 对比 `data/trend/baseline` 与 `data/trend/candidate` 的分钟级数据统计，确保字段分布一致。
4. **train-model**：执行 `scripts/train_trend_model.py train --model minute_tft --config config/models/minute_tft.yaml --rows 512`，基于合成数据完成预测、组合、强化学习与评估。
5. **deploy**：通过 `scripts/deploy_registry_version.py --version minute_tft-v1 --target-env staging` 推送最新模型版本。

所有步骤均可单独执行；CI 工作流在运行 PyTest 前也会触发环境检查与数据校验，保证后续训练输出稳定。

## 准备分钟级样例数据

数据验证与训练命令需要分钟粒度的蜡烛线。推荐使用以下脚本生成样例：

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

生成完成后可使用 `python scripts/validate_trend_datasets.py --baseline data/trend/baseline --candidate data/trend/candidate --mode table --interval 1m` 进行一致性检查。

## 运行训练与评估

- 本地快速体验：`python scripts/train_trend_model.py train --model minute_tft --config config/models/minute_tft.yaml --rows 256 --dry-run` 可查看训练载荷。
- 真实训练：移除 `--dry-run` 即会执行全部阶段并在 `logs/training/` 写入日志，成果摘要保存在 `training_summaries/`。
- 组合与强化学习：模型自动载入 `config/ensembles/minute_triple.yaml` 权重，并依据配置中的 RL 参数运行 APEX 训练，策略表现会随评估结果一并写入注册表。

## 质量保障清单

- ✅ 环境检查通过（`config/env_check_report.json` 无错误）。
- ✅ 数据验证成功（`validation_report.json` 中 `status` 全为 `passed`）。
- ✅ `pytest -k minute_models` 全绿，涵盖管线解析、训练载荷、组合策略、评估指标与 RL 奖励逻辑。
- ✅ `artifacts/registry` 下生成最新的 `minute_tft` 版本记录，包含策略得分与准确率等指标。

若任一环节失败，请参考《[分钟级模型故障排查](troubleshooting_minute_models.md)》。
