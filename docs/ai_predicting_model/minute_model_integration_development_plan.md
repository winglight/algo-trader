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

> 负责人、日期与状态将在项目启动会后填充；所有任务需在每个迭代结束时更新。

## 阶段 0：环境与治理准备
### 0.1 脚本：`scripts/generate_ai_model_ops_env.py`
- 新增 CLI 参数：`--check`、`--output-report`。
- 实现函数：
  - `collect_system_info()`：检测 Python 版本、CPU 核心、内存、磁盘、GPU、CUDA 驱动。
  - `check_services()`：验证 Redis、数据库等端口可达。
  - `check_dependencies(model_list)`：读取 `config/models/dependencies.yaml`，逐项尝试 `importlib.util.find_spec` 并输出缺失模块。
- 输出：`
  - `.env` 保持原逻辑，追加分钟级默认参数（`AI_MODEL_OPS_DATA_DEFAULT_INTERVAL=1m`、`AI_MODEL_OPS_DATA_SEQUENCE_LENGTH=1440`）。
  - `env_check_report.json`（硬件、依赖、建议命令）。

### 0.2 脚本：`scripts/bootstrap_models.sh`
- 接收 `--models`、`--conda-env`、`--pip-extra-index-url` 参数。
- 调用 `python -m pip install -r requirements/<model>.txt`；requirements 按模型拆分。
- 根据 `env_check_report.json` 输出缺失 GPU 驱动或库的提示。

### 0.3 依赖清单
- 新增 `requirements/models/` 目录：`tft.txt`, `patchtst.txt`, `nhits.txt`, `deeplob.txt`, `informer.txt`, `lightgbm.txt`, `finrl.txt`, `rllib_apex.txt`, `elegantrl.txt`。
- 在 `config/models/dependencies.yaml` 维护模型→依赖映射，供环境自检与自动安装使用。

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

### 1.2 模块：`src/ai/data/dataset_manager.py`
- 新增枚举 `DatasetOutputMode`。
- 更新 `prepare_split()`：根据 `output_mode` 调用不同转换器，支持 `return PatchDataset`, `LOBEncodedDataset`。
- 添加 `cache_tensor_split(job_id, split, tensor, kind)`，写入 `.npz`。
- 添加 `export_split(job_id, split, format, output_path)` 支持 JSON/Parquet/NPZ。
- 更新测试 `tests/ai/data/test_dataset_manager.py`：验证缓存与导出逻辑。

### 1.3 数据验证脚本：`scripts/validate_trend_datasets.py`
- 新增参数 `--interval`（默认 `1m`）、`--mode`（`table`/`patch`/`lob`）。
- 新增校验：
  - 均值/方差对比分钟级基准。
  - 缺失率阈值（默认 <2%）。
  - 补丁维度、LOB 维度。
- 输出报告：`validation_report.json`，供 CI 上传。

## 阶段 2：训练框架插件化
### 2.1 模块：`src/ai/training/trainer.py`
- 定义 `class PredictiveModelStage(Protocol)`：`setup()`, `run(job_id, payload, checkpoint_manager, artifacts)`。
- 新增 `self.prediction_cache: Dict[str, PredictionResult]`。
- 重构 `_build_stage_definitions()`：
  - 解析 `payload.models` 列表（如 `["tft", "patchtst", "lightgbm"]`）。
  - 按顺序插入 Stage：数据→所选预测阶段→组合→RL→评估。
- 新增方法 `run_combination_stage()` 调用 `CombinationEngine`。
- 更新单元测试 `tests/ai/training/test_trainer.py` 覆盖多模型组合。

### 2.2 模块：`src/ai/training/combination.py`
- 新建 `CombinationEngine`：
  - `load_config(path)` 解析 YAML（模型权重、stacking 类型、二级模型配置）。
  - `combine(prediction_cache)` 生成组合输出与置信度。
- 支持策略：`weighted_sum`, `stacking_regression`, `majority_vote`。

### 2.3 阶段 Handler
- 在 `src/ai/training/stages/` 新增：`tft_stage.py`, `patchtst_stage.py`, `nhits_stage.py`, `deeplob_stage.py`, `informer_stage.py`, `autoformer_stage.py`, `lightgbm_stage.py`。
- 每个 Stage：
  - `load_config()` 从 `config/models/<model>.yaml` 读取超参。
  - `prepare_datasets()` 调用 `DatasetManager` 对应模式。
  - `train()` 返回 `PredictionResult`（包含 `predictions`, `probabilities`, `confidence`, `artifacts`）。
  - `save_artifacts()` 写入 `artifacts/<model>/<job_id>/`。
- 更新集成测试 `tests/ai/training/test_model_stages.py`：mock 数据验证 Stage 输出格式。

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

### 3.2 目录 `src/ai/finance_models/`
- `deeplob.py`
  - 定义 `DeepLOBModel`, `DeepLOBConfig`, `train_deeplob()`。
  - 支持 `from_checkpoint()` 恢复。
- `informer.py`、`autoformer.py`
  - 包装第三方实现，提供统一接口 `forecast()`、`save_artifacts()`。
- `lightgbm_model.py`
  - 类 `LightGBMTrainer`，封装数据加载、训练、预测、特征重要性导出。
- 测试：`tests/ai/finance_models/test_deeplob.py` 等，使用小型张量。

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

### 4.2 Registry 辅助
- 模块：`src/ai/registry/registry_utils.py`
  - 函数 `capture_dependency_versions(model_list)`。
  - 函数 `generate_registry_manifest(version_id)` 输出 CSV/JSON。
- 脚本：`scripts/export_registry_manifest.py` 调用上述函数。

## 阶段 5：自动化脚本与部署
### 5.1 训练 CLI
- 更新 `scripts/train_trend_model.py`：
  - 新增子命令 `train`、`ensemble`, `self-check`。
  - `train`：读取 `--model`，合并 `config/models/<model>.yaml` 与 CLI 参数，构造 API payload。
  - `ensemble`：读取 `--ensemble-config`，调用组合引擎。
  - `self-check`：调用环境自检与数据验证。
- 交付物：
  - `training_summary_<job_id>.json`（版本号、指标、artifact 路径、耗时统计）。
  - `logs/training/<job_id>.log`，采用统一模板（头部记录 CLI 参数、Git 提交、数据快照；主体记录阶段耗时、异常堆栈）。
  - `docs/runbooks/train_trend_model.md`，包含脚本简介、参数说明、示例命令、常见报错处理与日志定位方法，随每次脚本参数调整更新。

### 5.2 自动化流水线
- 新建 `scripts/run_model_pipeline.py`：
  - 解析 YAML（示例 `pipelines/minute_models.yaml`）。
  - 按顺序执行：`bootstrap_models.sh` → `generate_ai_model_ops_env.py --check` → `validate_trend_datasets.py` → `train_trend_model.py` → `deploy_registry_version.py`。
  - 支持 `--dry-run`。
- 新建 `scripts/deploy_registry_version.py`：
  - 参数：`--version`, `--target-env`, `--dry-run`。
  - 调用内部 API 更新上线模型；成功后记录到 `logs/deployments.log`。
- 新建 `scripts/rollback_model.py`：根据版本号从 registry 恢复。
- 交付物：
  - `pipeline_runs/<timestamp>_<pipeline>.json`，记录每一步状态、耗时、输出产物路径。
  - `logs/pipeline/<timestamp>.log` 日志模板，包含执行节点、命令、返回码、错误摘要。
  - `docs/runbooks/pipeline_operations.md`，拆分章节（执行前检查、运行指引、异常处理、验收 checklist），记录 YAML 结构与扩展方法；季度审阅更新。
  - `docs/runbooks/deploy_registry_version.md` 与 `docs/runbooks/rollback_model.md`，分别描述部署/回滚脚本的参数、示例、权限要求、验证步骤、回滚验证表；如 API 或目标环境变更需同步更新。

### 5.3 配置与模板
- 在 `config/models/` 添加默认 YAML。
- 在 `config/ensembles/` 添加样例（TFT+Informer+LightGBM）。
- 在 `pipelines/` 添加 `minute_models.yaml`（覆盖安装、数据准备、训练、评估、上线）。

## 阶段 6：测试与文档
### 6.1 单元测试
- 覆盖所有新增模块：数据转换、模型训练、组合引擎、评估、RL 奖励。
- 使用 `pytest -k minute_models` 标签运行。

### 6.2 集成测试
- 新增 `tests/integration/test_minute_pipeline.py`：
  - 构造小型分钟级数据（24 小时）。
  - 运行 `train_trend_model.py --model tft --self-check`（mock 训练加速）。
  - 验证 registry 生成版本与指标。
- 对 RL 模块创建快速回合测试，确保奖励与策略文件生成。

### 6.3 CI/CD 集成
- 更新 `.github/workflows/ci.yml` 或自建 CI：
  - 运行环境自检（软失败）。
  - 执行数据验证脚本。
  - 运行关键单测（特征、组合、评估）。
  - 存档测试报告和指标。

### 6.4 文档交付
- 在 `docs/` 新增：
  - `minute_model_playbook.md`：环境搭建、数据准备、模型训练、评估、上线步骤。
  - `troubleshooting_minute_models.md`：常见错误与解决方案。
  - 更新 `README.md` 增加分钟级模型章节链接。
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
