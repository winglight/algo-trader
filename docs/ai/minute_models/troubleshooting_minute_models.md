# 分钟级模型故障排查

当 `minute_models` 流水线或相关测试失败时，可按照下列步骤定位并修复常见问题。

## 1. 环境自检失败

- **现象**：`python scripts/env/generate_ai_model_ops_env.py --check` 返回错误，`config/env_check_report.json` 中包含 `status: failed`。
- **排查**：
  - 确认 GPU / CUDA 依赖是否已安装；若无需 GPU，可在 `.env` 中禁用相关模型。
  - 查看 `report["dependencies"]` 的 `missing_modules` 字段，按提示执行 `pip install` 或运行 `./scripts/ai/bootstrap_models.sh`。
  - 若端口不可达，检查 `report["services"]` 中的 `connectivity` 报告，确认 Redis/MariaDB 地址及防火墙配置。

## 2. 数据验证差异超限

- **现象**：`scripts/ai/validate_trend_datasets.py` 抛出差异阈值异常，或 `validation_report.json` 中 `status: failed`。
- **排查**：
  - 确保 `data/trend/baseline` 与 `data/trend/candidate` 下的拆分名称一致（如 `train.json`、`validation.json`）。
  - 使用 `--relative-threshold`、`--absolute-threshold` 临时放宽标准，并根据报告中的 `field_differences` 定位异常字段。
  - 若缺失新闻字段，确认样例数据包含 `timestamp`，并在配置中启用/禁用 `fusion.enable_news_features` 以保持一致。

## 3. 训练载荷缺少分钟级配置

- **现象**：`pytest -k minute_models` 中 `test_minute_training_payload_includes_minute_overrides` 失败，提示时间框架或 Ensemble 缺失。
- **排查**：
  - 打开 `config/models/minute_tft.yaml`，确认 `timeframe: 1m`、`ensemble.config: minute_triple.yaml`、`rl.episodes` 等关键字段存在。
  - 若新增了模型参数，请同步更新单元测试或在配置中添加默认值，避免 `_build_training_payload` 回落到 CLI 默认。

## 4. 组合或 RL 奖励异常

- **现象**：组合阶段输出偏离预期，或 `FinRLTradingEnv` 奖励始终为负。
- **排查**：
  - 检查 `config/ensembles/minute_triple.yaml` 的权重是否归一，必要时运行 `pytest -k minute_models -vv` 查看断言信息。
  - 核实传入 `payload["risk"]` 的指标是否过大，`FinRLTradingEnv` 会按风险分数放大惩罚，可降低 `max_drawdown` 等值。
  - 若信心值过低，可在训练载荷中调高 `fusion.confidence_threshold` 或 `ensemble` 策略，以提升组合置信度。

## 5. Registry 未生成版本

- **现象**：集成测试或手动训练完成后，`artifacts/registry` 未出现 `minute_tft` 版本文件。
- **排查**：
  - 确认 `artifacts/` 目录具备写权限，或在配置中将 `artifact_base_path` 指向可写位置。
  - 检查训练日志 `logs/training/<job_id>.log`，确认 `evaluation` 阶段未报错。
  - 若注册表路径被缓存，可清理 `artifacts/registry/registry_index.json` 后重新执行训练。

若以上方法仍无法解决问题，请将完整日志、`env_check_report.json` 与 `validation_report.json` 附在 Issue 中，便于进一步定位。
