# 趋势数据集质量校验清单

本文档提供趋势概率预测数据管线在迁移后的质量校验指引，确保新旧产物在核心统计指标上一致，并为后续新闻特征对齐预留落地空间。

## 校验目标

1. **特征分布一致性**：训练、验证、测试等数据集在开高低收、成交量、收益率、新闻情绪等数值特征上的均值、方差与缺失率与基线保持一致。
2. **字段完整性**：迁移后数据集不应缺失既有字段，也不应新增未登记的数值字段。
3. **新闻特征预检**：确保 `news_sentiment`、`news_signal` 字段存在且类型正确，为后续真实新闻信号对齐做准备。

## 使用脚本

仓库提供 `scripts/ai/validate_trend_datasets.py` 脚本用于对比基线与候选数据集，可在任何虚拟环境中直接运行：

```bash
python scripts/ai/validate_trend_datasets.py \
  --baseline artifacts/baseline_job/datasets \
  --candidate artifacts/new_job/datasets \
  --splits train validation test
```

若未显式指定 `--splits`，脚本会自动寻找基线与候选目录中共同存在的 `<split>.json` 文件。脚本默认阈值如下：

| 指标 | 默认阈值 | 说明 |
| ---- | -------- | ---- |
| `--relative-threshold` | `0.05` | 当基线指标绝对值大于 `1e-6` 时采用，相当于允许 5% 的相对误差 |
| `--absolute-threshold` | `1e-6` | 基线值接近 0 时改用绝对误差比较，避免被噪声放大 |
| `--missing-threshold` | `0.02` | 缺失率（包含 `None` 或非数值）差异不得超过 2% |

执行后脚本会对每个数据集分片输出基线与候选的统计摘要，并给出 PASS/FAIL 结论。

## 常用参数

- `--relative-threshold <float>`：业务可以根据策略容忍度调高或调低相对误差阈值。
- `--missing-threshold <float>`：当需要严格控制缺失数据时可降低阈值。
- `--enforce-news-alignment`：开启后，若 `news_sentiment` 或 `news_signal` 字段缺失/类型错误将立即失败，用于上线前严格把关。

## 结果解读

- **PASS**：所有数值特征的均值、方差、缺失率均在阈值内，字段集合完全一致。
- **FAIL**：出现以下任一情况：
  - 某字段缺失或新增。
  - 数值特征的均值/方差差异超过阈值。
  - 缺失率差异超过阈值。
  - 在 `--enforce-news-alignment` 模式下，新闻特征字段不符合类型要求。

当脚本返回失败时，建议先定位输出中的具体字段，再回溯 `DatasetManager` 的特征处理链路或原始数据抓取逻辑。

## 新闻特征对齐建议

当前脚本内置占位校验，确保 `news_sentiment` 为数值类型、`news_signal` 为字符串或 `null`。在接入真实新闻特征后，建议扩展脚本实现以下能力：

1. 比较新闻时间戳与蜡烛时间戳差异是否落入容许窗口（例如 5 分钟）。
2. 检测不同粒度（1h、15m 等）下的新闻聚合策略是否一致。
3. 输出新闻信号缺失率与情绪得分分布，以支持持续监控。

## 验证流程建议

1. 准备迁移前后的数据集目录，并确认包含同名的分片文件，例如 `train.json`、`validation.json`、`test.json`。
2. 使用默认参数运行脚本，确认基本统计指标未异常。
3. 针对上线前的候选产物，启用 `--enforce-news-alignment` 做类型校验。
4. 如需长期监控，可将脚本接入 CI/CD 流程或定时任务，自动输出验证结果。

## 参考

- `docs/ai_predicting_model/development_plan.md` 阶段 2 步骤 2.2
- `src/ai/trend_probability/data/dataset_manager.py` 数据集落盘逻辑
- `src/ai/trend_probability/data/feature_extractor.py` 特征字段来源
