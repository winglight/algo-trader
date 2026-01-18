# 分钟级模型集成开发计划

| 序号 | 模块/任务 | 负责人 | 开始日期 | 计划完成 | 当前状态 | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 环境脚本改造与依赖自检 |  |  |  | 未开始 | 生成 `.env`、硬件检测、依赖报告 |
| 2 | 分钟级数据扩展（FeatureExtractor & DatasetManager） |  |  |  | 未开始 | 支持静态特征、补丁、LOB、多尺度 |
| 3 | 训练框架插件化（Trainer & Stage 定义） |  |  |  | 未开始 | 动态阶段、预测缓存、组合引擎 |
| 4 | 模型实现（TFT/PatchTST/N-HiTS/DeepLOB/Informer/LightGBM） |  |  |  | 未开始 | 模型类、配置、训练循环 |
| 5 | 强化学习适配（FinRL/APEX-DQN/ElegantRL） |  |  |  | 未开始 | 环境包装、奖励配置、策略导出 |
| 6 | 自动化脚本与管线（训练、部署、回滚） |  |  |  | 未开始 | CLI、YAML 流水线、部署脚本 |
| 7 | 评估与注册扩展、组合策略 |  |  |  | 未开始 | 指标适配、组合权重、metadata |
| 8 | 测试与文档交付 |  |  |  | 未开始 | 单元/集成测试、操作手册 |
| 9 | Datasets/Models 标签页改造与兼容性校验 |  |  |  | 待需求确认 | UI 改造、兼容性校验、转换器映射 |
| 10 | 模型训练监控 Telemetry 与通知联动 |  |  |  | 待需求确认 | 进度抽屉、事件、通知中心更新 |
| 11 | Job Wizard 向导与模板管理 |  |  |  | 待需求确认 | 作业模板、数据规模预览、训练时间估算 |
| 12 | 风险与运营保障措施落地 |  |  |  | 待需求确认 | 数据质量警戒、资源退避、回滚策略 |

> 负责人、日期与状态将在项目启动会后填充；所有任务需在每个迭代结束时更新。

## 阶段 0：环境与治理准备
### 0.1 脚本：`scripts/env/generate_ai_model_ops_env.py`
- 新增 CLI 参数：`--check`、`--output-report`。
- 实现函数：
  - `collect_system_info()`：检测 Python 版本、CPU 核心、内存、磁盘、GPU、CUDA 驱动。
  - `check_services()`：验证 Redis、数据库等端口可达。
  - `check_dependencies(model_list)`：读取 `config/models/dependencies.yaml`，逐项尝试 `importlib.util.find_spec` 并输出缺失模块。
- 输出：`
  - `.env` 保持原逻辑，追加分钟级默认参数（`AI_MODEL_OPS_DATA_DEFAULT_INTERVAL=1m`、`AI_MODEL_OPS_DATA_SEQUENCE_LENGTH=1440`）。
  - `env_check_report.json`（硬件、依赖、建议命令）。
#### 验收目标与验证
- 验收目标：在支持的硬件与依赖环境中自动生成 `.env` 文件并输出完整的 `env_check_report.json`，覆盖所有配置键值且无缺失字段。
- 验证方法：执行 `python scripts/env/generate_ai_model_ops_env.py --check --output-report`，通过脚本日志与生成文件校验；在 CI 中审阅报告字段。
- 责任角色与成功判据：平台运维（SRE）确认脚本运行一次生成文件完整且无错误退出码即视为通过。

### 0.2 脚本：`scripts/ai/bootstrap_models.sh`
- 接收 `--models`、`--conda-env`、`--pip-extra-index-url` 参数。
- 调用 `python -m pip install -r requirements/<model>.txt`；requirements 按模型拆分。
- 根据 `env_check_report.json` 输出缺失 GPU 驱动或库的提示。
#### 验收目标与验证
- 验收目标：脚本可针对任意模型子集完成依赖安装并根据 `env_check_report.json` 输出针对性的缺失提示。
- 验证方法：在测试环境执行 `./scripts/ai/bootstrap_models.sh --models tft,lightgbm --conda-env test`，检查日志与安装结果；通过回放脚本输出确认提示信息。
- 责任角色与成功判据：DevOps 工程师验证脚本对至少两种模型组合执行成功（返回码 0）并生成提示信息后完成验收。

### 0.3 依赖清单
- 新增 `requirements/models/` 目录：`tft.txt`, `patchtst.txt`, `nhits.txt`, `deeplob.txt`, `informer.txt`, `lightgbm.txt`, `finrl.txt`, `rllib_apex.txt`, `elegantrl.txt`。
- 在 `config/models/dependencies.yaml` 维护模型→依赖映射，供环境自检与自动安装使用。
#### 验收目标与验证
- 验收目标：针对每个模型提供独立的依赖文件并与 `dependencies.yaml` 一致，确保脚本可以读取并完成依赖校验。
- 验证方法：通过 `python scripts/env/generate_ai_model_ops_env.py --check` 自动校验依赖映射，并由代码审查确认文件清单完整；可选运行单元测试覆盖映射解析。
- 责任角色与成功判据：配置管理员确认所有模型依赖在自检报告中均被识别且无缺失项即通过验收。

## 阶段 1：数据层开发
### 1.1 模块：`src/ai/data/feature_extractor.py`
- 添加类 `StaticFeatureBuilder`（方法：`build_static_features(records)`）。
- 添加类 `CalendarFeatureBuilder`（方法：`build_time_features(records, tz)`）。
- 添加函数 `build_patch_tensor(records, patch_len, stride, feature_list)` 返回 `np.ndarray`。
- 添加函数 `build_lob_tensor(order_book_records, depth_levels, time_steps)`。
- 扩展 `FeatureExtractor.transform()`：
  - 接受 `output_mode`（`table`/`patch`/`lob`/`tft`）。
  - 在 `table` 模式下输出技术指标（新增 `IndicatorLibrary` 子模块，函数 `compute_rsi`, `compute_macd`, `compute_vwap` 等）。
- 更新单元测试 `tests/ai/data/test_feature_extractor.py`：覆盖新模式与指标。
#### 验收目标与验证
- 验收目标：`FeatureExtractor` 在各输出模式下均能生成预期维度数据并通过新增指标计算验证。
- 验证方法：运行 `pytest tests/ai/data/test_feature_extractor.py`，并在开发环境执行示例数据转换脚本比对输出维度。
- 责任角色与成功判据：数据工程师确认测试全部通过且示例转换结果符合指标定义后完成验收。

### 1.2 模块：`src/ai/data/dataset_manager.py`
- 新增枚举 `DatasetOutputMode`。
- 更新 `prepare_split()`：根据 `output_mode` 调用不同转换器，支持 `return PatchDataset`, `LOBEncodedDataset`。
- 添加 `cache_tensor_split(job_id, split, tensor, kind)`，写入 `.npz`。
- 添加 `export_split(job_id, split, format, output_path)` 支持 JSON/Parquet/NPZ。
- 更新测试 `tests/ai/data/test_dataset_manager.py`：验证缓存与导出逻辑。
#### 验收目标与验证
- 验收目标：`DatasetManager` 能够按照配置输出不同数据集类型，并正确缓存与导出指定格式文件。
- 验证方法：执行 `pytest tests/ai/data/test_dataset_manager.py`；手动检查生成的 `.npz` 与导出文件结构。
- 责任角色与成功判据：数据平台工程师验证所有测试通过且导出的示例文件可被下游加载后视为验收通过。

### 1.3 数据验证脚本：`scripts/ai/validate_trend_datasets.py`
- 新增参数 `--interval`（默认 `1m`）、`--mode`（`table`/`patch`/`lob`）。
- 新增校验：
  - 均值/方差对比分钟级基准。
  - 缺失率阈值（默认 <2%）。
  - 补丁维度、LOB 维度。
- 输出报告：`validation_report.json`，供 CI 上传。
#### 验收目标与验证
- 验收目标：脚本可输出包含统计指标与异常提示的 `validation_report.json`，对超出阈值的数据集给出失败标识。
- 验证方法：执行 `python scripts/ai/validate_trend_datasets.py --interval 1m --mode patch --output validation_report.json`，审阅报告内容并在 CI 中比对阈值。
- 责任角色与成功判据：质量工程师确认脚本对正常数据返回通过状态，对构造异常数据返回失败状态，即完成验收。

## 阶段 2：训练框架插件化
### 2.1 模块：`src/ai/training/trainer.py`
- 定义 `class PredictiveModelStage(Protocol)`：`setup()`, `run(job_id, payload, checkpoint_manager, artifacts)`。
- 新增 `self.prediction_cache: Dict[str, PredictionResult]`。
- 重构 `_build_stage_definitions()`：
  - 解析 `payload.models` 列表（如 `["tft", "patchtst", "lightgbm"]`）。
  - 按顺序插入 Stage：数据→所选预测阶段→组合→RL→评估。
- 新增方法 `run_combination_stage()` 调用 `CombinationEngine`。
- 更新单元测试 `tests/ai/training/test_trainer.py` 覆盖多模型组合。
#### 验收目标与验证
- 验收目标：Trainer 能根据 `payload.models` 自动构建阶段流水线，缓存预测结果并支持组合阶段调用。
- 验证方法：运行 `pytest tests/ai/training/test_trainer.py`，并通过集成演示脚本模拟多模型队列执行，确认组合输出生成。
- 责任角色与成功判据：后端架构师确保测试覆盖多模型场景且演示脚本产生的预测缓存与组合结果正确后完成验收。

### 2.2 模块：`src/ai/training/combination.py`
- 新建 `CombinationEngine`：
  - `load_config(path)` 解析 YAML（模型权重、stacking 类型、二级模型配置）。
  - `combine(prediction_cache)` 生成组合输出与置信度。
- 支持策略：`weighted_sum`, `stacking_regression`, `majority_vote`。
#### 验收目标与验证
- 验收目标：组合引擎支持三种策略并生成包含置信度的统一输出格式。
- 验证方法：编写 `tests/ai/training/test_combination_engine.py` 或在现有集成测试中模拟预测缓存，运行 `pytest` 验证策略逻辑；审阅生成的组合配置解析日志。
- 责任角色与成功判据：量化研究员确认组合结果与预期权重对齐且测试覆盖全部策略后完成验收。

### 2.3 阶段 Handler
- 在 `src/ai/training/stages/` 新增：`tft_stage.py`, `patchtst_stage.py`, `nhits_stage.py`, `deeplob_stage.py`, `informer_stage.py`, `autoformer_stage.py`, `lightgbm_stage.py`。
- 每个 Stage：
  - `load_config()` 从 `config/models/<model>.yaml` 读取超参。
  - `prepare_datasets()` 调用 `DatasetManager` 对应模式。
  - `train()` 返回 `PredictionResult`（包含 `predictions`, `probabilities`, `confidence`, `artifacts`）。
  - `save_artifacts()` 写入 `artifacts/<model>/<job_id>/`。
- 更新集成测试 `tests/ai/training/test_model_stages.py`：mock 数据验证 Stage 输出格式。
#### 验收目标与验证
- 验收目标：所有 Stage Handler 能够基于配置完成数据准备、训练并输出统一的 `PredictionResult` 结构与对应 artifact。
- 验证方法：运行 `pytest tests/ai/training/test_model_stages.py`，并通过演示 CLI 触发任一模型训练流程，检查生成的 artifact 目录。
- 责任角色与成功判据：训练平台负责人确认测试通过且 CLI 产出包含预测、概率与置信度字段的结果后视为验收完成。

## 阶段 3：模型实现
### 3.1 目录 `src/ai/timeseries/`
- `tft.py`
  - 类 `TFTModel(pl.LightningModule)`，方法 `forward`, `training_step`, `validation_step`, `configure_optimizers`。
  - 工厂函数 `build_tft_model(config, metadata)`。
- `patchtst.py`
  - 定义 `PatchEmbedding`, `TransformerBlock`, `PatchTSTModel`。
  - 提供 `create_dataloader(dataset, config)`。
- `nhits.py`
  - 类 `NHitsModel`，包含多分辨率 stack 与 `forecast()`。
- 测试：`tests/ai/timeseries/test_tft.py`, `test_patchtst.py`, `test_nhits.py` 使用合成数据。
#### 验收目标与验证
- 验收目标：
  - TFT：在验证集上达到 MAPE ≤ 8% 或等效阈值，并生成 Lightning checkpoint。
  - PatchTST：在多步预测任务中实现 sMAPE ≤ 10%，输出 attention 可视化 artifact。
  - N-HiTS：在合成数据上达到 RMSE 相较基线 LSTM 提升 ≥ 5%，并支持 `forecast()` 导出。
- 验证方法：运行 `pytest tests/ai/timeseries/test_tft.py tests/ai/timeseries/test_patchtst.py tests/ai/timeseries/test_nhits.py`；在沙箱数据集上执行训练脚本收集指标并附带可视化或 checkpoint 报告。
- 责任角色与成功判据：时间序列模型工程师负责训练与评估，当上述指标达到或优于阈值且报告提交至模型仓库后视为通过。

### 3.2 目录 `src/ai/finance_models/`
- `deeplob.py`
  - 定义 `DeepLOBModel`, `DeepLOBConfig`, `train_deeplob()`。
  - 支持 `from_checkpoint()` 恢复。
- `informer.py`、`autoformer.py`
  - 包装第三方实现，提供统一接口 `forecast()`、`save_artifacts()`。
- `lightgbm_model.py`
  - 类 `LightGBMTrainer`，封装数据加载、训练、预测、特征重要性导出。
- 测试：`tests/ai/finance_models/test_deeplob.py` 等，使用小型张量。
#### 验收目标与验证
- 验收目标：
  - DeepLOB：在订单流回测中达到分类准确率 ≥ 70%，并能从 checkpoint 成功恢复。
  - Informer/Autoformer：针对分钟级序列预测达成 MAE ≤ 0.015（标准化尺度），并生成 `forecast()` 输出示例。
  - LightGBM：完成训练后输出特征重要性 JSON，验证 AUC ≥ 0.65。
- 验证方法：执行 `pytest tests/ai/finance_models/test_deeplob.py tests/ai/finance_models/test_informer.py tests/ai/finance_models/test_autoformer.py tests/ai/finance_models/test_lightgbm_model.py`（或相应用例）；运行回测脚本并上传性能报告。
- 责任角色与成功判据：量化建模工程师负责编排训练，当所有模型达标并提交性能报告及 artifact 链接后视为验收成功。

### 3.3 目录 `src/ai/rl_agents/`
- `finrl_adapter.py`
  - 类 `FinRLEnvironment`（方法 `reset`, `step`, `render`）。
  - 函数 `train_finrl(config, dataset, combination_output)` 返回策略、统计指标。
- `rllib_apex.py`
  - 类 `ApexDQNTrainerWrapper`，封装 Ray 集群管理与 checkpoint。
  - 提供 CLI `python -m ai.rl_agents.rllib_apex --config path.yaml` 用于调试。
- `elegantrl_sac.py`
  - 函数 `train_sac(config, dataset, reward_config)`，保存 actor/critic。
- 测试：`tests/ai/rl_agents/test_finrl.py`, `test_rllib_apex.py`, `test_elegantrl.py` 使用 mock 环境。
#### 验收目标与验证
- 验收目标：
  - FinRL 训练策略在回测中实现年化收益率 ≥ 12% 且最大回撤 ≤ 8%。
  - APEX-DQN Wrapper 可在多节点模拟中完成 1 小时训练并生成 checkpoint，平均 reward 较基线提升 ≥ 5%。
  - ElegantRL SAC 训练可导出 actor/critic 权重并生成含回报曲线的报告。
- 验证方法：运行相应单元测试；通过 `python -m ai.rl_agents.rllib_apex --config ...` 和 FinRL/ElegantRL 训练脚本复现实验，输出回测报告与训练日志。
- 责任角色与成功判据：强化学习工程师确保指标达到阈值、checkpoint/权重与报告归档到共享存储，即完成验收。

## 阶段 4：评估、注册与组合
### 4.1 模块：`src/ai/evaluation/evaluator.py`
- 新增数据类 `EvaluationMetrics` 包含 `timeseries_metrics`, `classification_metrics`, `rl_metrics`。
- `evaluate_timeseries(predictions, targets, config)` 计算 MAE、RMSE、MAPE、sMAPE、coverage。
- `evaluate_classification(probabilities, labels)` 计算 Precision、Recall、F1、ROC-AUC。
- `evaluate_rl(trade_log, config)` 计算 Sharpe、Sortino、Max Drawdown、Hit Rate。
- 扩展 `persist_report()`：写入
  - `metadata.model_family`
  - `metadata.dependency_versions`
  - `metadata.reward_config`
  - `metadata.ensemble_weights`
  - `artifacts.prediction_paths`
- 更新测试 `tests/ai/evaluation/test_evaluator.py` 覆盖新指标。
#### 验收目标与验证
- 验收目标：评估模块可生成包含三类指标的结构化报告，并支持元数据与 artifact 路径持久化。
- 验证方法：运行 `pytest tests/ai/evaluation/test_evaluator.py`；通过示例评估脚本生成报告文件，人工审阅指标字段与格式。
- 责任角色与成功判据：评估负责人确认测试通过且报告模板满足审计需求后完成验收。

### 4.2 Registry 辅助
- 模块：`src/ai/registry/registry_utils.py`
  - 函数 `capture_dependency_versions(model_list)`。
  - 函数 `generate_registry_manifest(version_id)` 输出 CSV/JSON。
- 脚本：`scripts/deploy/export_registry_manifest.py` 调用上述函数。
#### 验收目标与验证
- 验收目标：注册工具可导出包含依赖版本、模型元数据的 CSV/JSON，并与评估报告保持一致。
- 验证方法：运行 `python scripts/deploy/export_registry_manifest.py --version demo` 生成样例清单，人工核对字段；可在 CI 中比较输出与预期模板。
- 责任角色与成功判据：模型运营人员确认导出的清单在注册系统成功导入且字段齐全后完成验收。

## 阶段 5：自动化脚本与部署
### 5.1 训练 CLI
- 更新 `scripts/ai/train_trend_model.py`：
  - 新增子命令 `train`、`ensemble`, `self-check`。
  - `train`：读取 `--model`，合并 `config/models/<model>.yaml` 与 CLI 参数，构造 API payload。
  - `ensemble`：读取 `--ensemble-config`，调用组合引擎。
  - `self-check`：调用环境自检与数据验证。
- 输出：训练完成后生成 `training_summary_<job_id>.json`，包含版本号、指标、artifact 路径。
#### 验收目标与验证
- 验收目标：CLI 支持三种子命令并生成结构化的训练总结，包含指标、版本、artifact。
- 验证方法：执行 `python scripts/ai/train_trend_model.py train --model tft --dry-run`（如有）和 `ensemble`、`self-check` 命令，检查输出文件内容；在 CI 中运行针对 CLI 的单元或冒烟测试。
- 责任角色与成功判据：自动化工具开发者确认三种子命令执行成功且生成的 `training_summary` 字段完整后完成验收。
- 交付物：
  - `training_summary_<job_id>.json`（版本号、指标、artifact 路径、耗时统计）。
  - `logs/training/<job_id>.log`，采用统一模板（头部记录 CLI 参数、Git 提交、数据快照；主体记录阶段耗时、异常堆栈）。
  - `docs/runbooks/train_trend_model.md`，包含脚本简介、参数说明、示例命令、常见报错处理与日志定位方法，随每次脚本参数调整更新。

### 5.2 自动化流水线
- 新建 `scripts/ai/run_model_pipeline.py`：
  - 解析 YAML（示例 `pipelines/minute_models.yaml`）。
  - 按顺序执行：`bootstrap_models.sh` → `generate_ai_model_ops_env.py --check` → `validate_trend_datasets.py` → `train_trend_model.py` → `deploy_registry_version.py`。
  - 支持 `--dry-run`。
- 新建 `scripts/deploy/deploy_registry_version.py`：
  - 参数：`--version`, `--target-env`, `--dry-run`。
  - 调用内部 API 更新上线模型；成功后记录到 `logs/deployments.log`。
- 新建 `scripts/ai/rollback_model.py`：根据版本号从 registry 恢复。
#### 验收目标与验证
- 验收目标：流水线脚本可根据 YAML 配置串联执行全流程，支持干跑与实际部署，同时记录部署日志。
- 验证方法：运行 `python scripts/ai/run_model_pipeline.py --config pipelines/minute_models.yaml --dry-run` 验证流程顺序，再在沙箱环境执行真实部署并检查 `logs/deployments.log`；通过回滚脚本恢复指定版本。
- 责任角色与成功判据：发布经理确认干跑与真实执行均成功、日志记录完整且回滚脚本有效后完成验收。
- 交付物：
  - `pipeline_runs/<timestamp>_<pipeline>.json`，记录每一步状态、耗时、输出产物路径。
  - `logs/pipeline/<timestamp>.log` 日志模板，包含执行节点、命令、返回码、错误摘要。
  - `docs/runbooks/pipeline_operations.md`，拆分章节（执行前检查、运行指引、异常处理、验收 checklist），记录 YAML 结构与扩展方法；季度审阅更新。
  - `docs/runbooks/deploy_registry_version.md` 与 `docs/runbooks/rollback_model.md`，分别描述部署/回滚脚本的参数、示例、权限要求、验证步骤、回滚验证表；如 API 或目标环境变更需同步更新。

### 5.3 配置与模板
- 在 `config/models/` 添加默认 YAML。
#### 验收目标与验证
- 验收目标：为每个模型提供默认配置模板，覆盖训练、评估、部署所需关键参数，并与 CLI 解析兼容。
- 验证方法：通过代码审查确认模板字段与文档一致；运行 `python scripts/ai/train_trend_model.py train --model tft --config config/models/tft.yaml`（示例）验证加载成功。
- 责任角色与成功判据：配置管理员与模型负责人联合签字确认模板在训练 CLI 中加载成功且参数无缺漏后完成验收。
- 在 `config/ensembles/` 添加样例（TFT+Informer+LightGBM）。
- 在 `pipelines/` 添加 `minute_models.yaml`（覆盖安装、数据准备、训练、评估、上线）。

## 阶段 6：测试与文档
### 6.1 单元测试
- 覆盖所有新增模块：数据转换、模型训练、组合引擎、评估、RL 奖励。
- 使用 `pytest -k minute_models` 标签运行。
#### 验收目标与验证
- 验收目标：单元测试集合覆盖关键模块并在 CI 中稳定通过。
- 验证方法：执行 `pytest -k minute_models`，生成覆盖率报告并审阅失败用例清单。
- 责任角色与成功判据：测试工程师确认测试通过率 100%、覆盖率达到既定阈值（≥ 80%）后验收。

### 6.2 集成测试
- 新增 `tests/integration/test_minute_pipeline.py`：
  - 构造小型分钟级数据（24 小时）。
  - 运行 `train_trend_model.py --model tft --self-check`（mock 训练加速）。
  - 验证 registry 生成版本与指标。
- 对 RL 模块创建快速回合测试，确保奖励与策略文件生成。
#### 验收目标与验证
- 验收目标：集成测试可在受控数据集上完整运行分钟级管线并生成 registry 记录和策略文件。
- 验证方法：运行 `pytest tests/integration/test_minute_pipeline.py`，检查生成的 registry 记录与 RL 策略文件；复查日志无严重错误。
- 责任角色与成功判据：系统测试负责人确认测试脚本通过且产出文件满足预期结构后完成验收。

### 6.3 CI/CD 集成
- 更新 `.github/workflows/ci.yml` 或自建 CI：
  - 运行环境自检（软失败）。
  - 执行数据验证脚本。
  - 运行关键单测（特征、组合、评估）。
  - 存档测试报告和指标。
#### 验收目标与验证
- 验收目标：CI/CD 流程能够自动触发环境自检、数据验证与核心测试，并归档报告。
- 验证方法：在 CI 中触发构建，检查流水线执行历史与存档的报告附件；通过代码审查确认 workflow 配置。
- 责任角色与成功判据：DevOps 负责人验证两次连续构建均成功且生成的报告可在平台访问后完成验收。

### 6.4 文档交付
- 在 `docs/` 新增：
  - `minute_model_playbook.md`：环境搭建、数据准备、模型训练、评估、上线步骤。
  - `troubleshooting_minute_models.md`：常见错误与解决方案。
  - 更新 `README.md` 增加分钟级模型章节链接。
#### 验收目标与验证
- 验收目标：交付文档覆盖搭建、训练、评估、上线及故障处理流程，并与代码保持一致。
- 验证方法：文档评审会议中由跨职能团队逐章审阅；确认 README 链接可访问。
- 责任角色与成功判据：技术写作负责人收集团队审批记录并确认文档发布到知识库后验收。
  - `docs/runbooks/README.md`：汇总运维脚本文档位置、内容结构（概述、前提条件、操作流程、日志/产物、回滚策略）、更新频率（季度评审或脚本改动时更新），并给出贡献指南。

## 阶段 7：验收与迭代
- 验收标准：
  - 所有模型可在分钟级数据上完成训练与评估。
  - Registry metadata 完整记录依赖与奖励配置。
  - 自动化脚本可一键执行从安装到上线模拟。
  - 阶段 5 交付的 `training_summary`、流水线运行记录与运维 runbook 齐备，并通过运维演练验收。
- 迭代策略：
  - 每个迭代结束进行回顾，调整模型组合权重。
  - 建立周度再训练计划，调用 `run_model_pipeline.py` 批量运行。
  - 监控线上指标，若异常触发 `rollback_model.py`。
#### 验收目标与验证
- 验收目标：阶段性验收确认全链路可运行、指标与注册信息完备，并形成持续迭代机制。
- 验证方法：组织跨部门验收会议，演示完整流水线执行，审阅指标报表与 registry 清单；建立迭代看板跟踪后续任务。
- 责任角色与成功判据：项目经理协调相关负责人完成验收会议记录并在迭代看板中创建后续行动项即视为达成。
