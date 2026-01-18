# 分钟级模型集成总体方案

## 1. 平台现状与改造目标
- **训练架构**：`TrainingRunner` 负责串联阶段、事件广播（WebSocket/Celery）与检查点落盘；默认阶段序列由 `Trainer.build_stage_definitions()` 返回的数据→BNN→RL→评估。每个阶段在 `artifacts/checkpoints/<job_id>/` 产生日志与模型权重。
- **配置入口**：全局配置集中在 `AiModelOpsSettings`。当前默认粒度为 1 小时、窗口长度 256。目标是通过 `.env` 或 API 覆盖 `data.default_interval="1m"` 与 `data.sequence_length>=1440`，并允许针对单个训练任务追加自定义窗口。
- **数据管线**：`DatasetManager.prepare_split()` 调用 `FeatureExtractor.transform()`，输出 K 线字段、新闻信号与 `return_rate`。需扩展静态特征、补丁化输入、LOB 张量、多分辨率聚合，满足所有候选模型的输入需求。
- **强化学习阶段**：`RLAgent.improve_policy()` 接收 `probabilities` 与 `return_rate` 计算奖励。计划保留统一接口，新增 FinRL、APEX-DQN、ElegantRL 实现，并支持自定义奖励配置。
- **评估注册**：`Evaluator.persist_report()` 写入 `TrendModelRegistry`，生成版本 JSON（指标、策略得分、artifact 路径）。集成新模型时需扩展指标 schema、记录依赖版本与奖励函数。

### 1.1 平台 UI 更新
- **数据集标签页（Datasets 标签页）改造**：
  - 标签页顶部新增“当前模型”信息条，展示模型家族、版本、输入粒度以及预期特征模式（表格/补丁/LOB）。
  - 列表视图扩展列：`数据窗口`（样本长度）、`时间粒度`、`特征模式`、`最近校验时间` 与 `校验结果`；支持按校验状态、粒度筛选。
  - 行内操作包含“运行兼容性校验”“查看转换映射”“设置默认转换器”，与原有“预览”“下载”共存。
  - 详情抽屉新增“兼容性历史”时间线、`Feature Schema` 差异高亮，以及最近一次转换日志。
- **兼容性校验规则**：
  1. 校验 `timeframe` 是否与当前模型要求匹配（允许映射关系，如分钟数据支持向小时模型聚合，反之不允许）。
  2. 检查 `sequence_length` ≥ 模型最小窗口；若模型需要多分辨率输入，还需验证 `multiscale_buckets` 完整。
  3. 比对 `feature_schema`：字段名称、类型、缺失率阈值须与模型模板一致；补丁模型要求 `patch_len`、`stride` 字段存在。
  4. 校验 `label_type` 与模型任务一致（回归、分类、策略信号）。
  5. 若模型绑定特定转换器，需确认数据集提供的 `converter_id` 在允许列表内。
- **错误与通知行为**：
  - 校验失败时在行内显示红色状态标签与错误摘要；点击展开显示详细原因与建议操作（例如“请运行 PatchTensor 转换器补齐 patch_len”）。
  - 若存在阻断性错误（粒度、label 类型不符），禁用“开始训练”按钮并弹出模态提示；模态提供跳转到数据转换任务或创建新数据集的快捷链接。
  - 警告级别问题（如缺失值接近阈值）以黄色提示显示，可继续训练但会记录在训练启动日志，并在通知中心推送提醒。
- **数据转换器下拉框**：
  - 下拉框位于数据集详情与训练配置表单中，用于选择 `DataConverter` 预处理链；默认值根据当前模型的 `preferred_converter` 自动填充。
  - 可选项：`RawForwardFill`（默认轻量清洗）、`PatchTensorBuilder`（生成补丁张量，默认 PatchTST/N-HiTS）、`LOBAssembler`（构造 LOB 张量，默认 DeepLOB/RLlib APEX）、`CalendarFeatureAugmentor`（补充时间特征，默认 TFT/Informer/Autoformer）、`FactorTableComposer`（输出结构化因子，默认 LightGBM）。
  - 映射关系：
    - 时序预测模型（TFT、Informer、Autoformer）→ `CalendarFeatureAugmentor` + `RawForwardFill` 组合。
    - 补丁模型（PatchTST、N-HiTS）→ `PatchTensorBuilder`，可叠加 `CalendarFeatureAugmentor`。
    - LOB/高频模型（DeepLOB、RLlib APEX-DQN）→ `LOBAssembler`。
    - 因子模型（LightGBM）→ `FactorTableComposer`。
    - 强化学习策略（FinRL、ElegantRL SAC）可选 `CalendarFeatureAugmentor` + `FactorTableComposer`，若引入深度预测概率则允许添加 `PatchTensorBuilder` 结果作为外生特征。
  - 当模型不支持某转换器时将其设为禁用并显示提示（例如“DeepLOB 不支持 FactorTableComposer”）。
- **模型标签页（Models 标签页）**：
  - 结构：采用左右分栏布局，左侧为模型分组导航（`时间序列预测`、`补丁 Transformer`、`LOB/高频`、`强化学习`、`因子/树模型` 等），右侧显示所选分组内的模型卡片列表。
  - 模型卡片包含：名称、版本、状态徽章（可用/维护中/下线）、核心能力标签、所需数据粒度、默认数据转换器以及最近一次训练摘要（时间、主要指标）。
  - 卡片内嵌“开始训练”“查看详情”“设为默认”操作按钮，并展示当前部署环境的兼容性检查状态（与环境自检结果联动）。
  - 标签页顶部提供“Choose model（选择模型）”下拉框与“模型说明”侧边信息栏；信息栏根据所选模型动态展示适配数据集、推荐参数模板、风险提示。

#### Choose model 下拉框 & 模型说明文案联动
- **数据来源**：
  - 下拉框的可选项由后端 `ModelCatalogService.list_supported_models()` 返回的 `supported_models` 列表驱动；该列表从 `AiModelOpsSettings.supported_model_families` 与注册中心元数据合并而来，自动过滤被标记为 `deprecated` 的模型。
  - 模型清单、家族与推荐转换器的权威来源为 `config/models/model_catalog.yaml`，`AiModelOpsSettings.catalog_models` 会读取该文件并提供给服务端与前端统一使用。
  - 每个选项包含 `model_key`、`display_name`、`family`、`capabilities`、`default_dataset_requirements`，并缓存于前端 `modelCatalogStore`，供 UI 与 Telemetry 共用。
- **加载与刷新策略**：
  - 首次进入页面时发起 `GET /api/model-catalog?supported=true` 请求填充；用户切换工作区或手动点击“刷新列表”时重新拉取，并在加载期间显示骨架屏。
  - 如果 `supported_models` 为空或接口失败，展示空状态与重试按钮，并记录 `model_catalog_fetch_failed` 事件。
- **上下文文案联动**：
  - 用户选择下拉框某项后触发 `modelCatalogStore.selectModel(model_key)`，该动作会：
    1. 将所选模型记录在训练配置表单的 `selected_model` 字段，并广播 `model_selection_changed` 事件。
    2. 拉取 `GET /api/models/{model_key}/contextual-copy`（或读取预置 JSON）获取说明内容，包含“适用场景”“所需数据特征”“推荐训练参数”“上线提示”。
    3. 将文案渲染至侧边信息栏，同时更新“开始训练”按钮的默认参数、默认数据集过滤条件与转换器推荐提示。
  - 当切换到与当前数据集不兼容的模型时，文案区域顶部显示警示条，说明需补齐的字段或粒度；同时禁用训练按钮并提示“查看兼容性详情”。

#### 模型训练进度与结果 Telemetry 要求
- **UI 元素**：
  - 标签页右上方提供“训练监控”抽屉入口，选定模型后显示实时进度组件。
  - 抽屉内包含：
    - `ProgressBar`：根据训练任务阶段（数据校验→特征生成→模型训练→评估→注册）动态更新百分比。
    - `LatestJobStatus` 卡片：展示任务 ID、当前阶段、已耗时、GPU 使用率/显存、最近 3 条日志摘要。
    - `HistoryTimeline`：列出最近 10 次同模型训练记录，包含启动者、耗时、关键指标（例如 MAE/Sharpe）、最终状态（成功/失败/取消）。
- **Telemetry/事件要求**：
  - 记录 `training_progress_update`（阶段、百分比、耗时、错误码）、`training_stage_completed`（阶段、耗时、artifact 链接）、`training_job_completed`（结果、指标摘要）三类核心事件，均需带上 `model_key`、`dataset_id`、`job_id`。
  - UI 侧在接收事件后写入 `TelemetryBuffer`，用于告警、仪表盘与历史记录；当用户主动刷新或切换模型时提交 `model_training_monitor_viewed` 事件以统计使用频次。
  - 若训练失败，生成 `training_job_failed` 事件并自动附带 `failure_stage`、`stacktrace_hash`；UI 在进度条上标记失败阶段并提供重试入口。
- **跨页面联动**：
  - 训练完成（成功或失败）后推送通知中心消息，同时在 Models 标签页卡片上更新“最近训练”摘要。
  - 历史记录支持按模型家族、数据集、时间范围筛选，且可深链至 `TrendModelRegistry` 查看完整评估报告。

## 2. 通用基础设施设计
1. **环境自检**
   - 在 `scripts/env/generate_ai_model_ops_env.py` 中新增 `--check` 选项，检测 Python、CUDA、GPU 显存、磁盘容量、Redis/Kafka 服务连通性，并验证模型依赖。
   - 输出 `env_check_report.json`（包含结果与建议），失败时自动生成安装命令。
2. **依赖安装模板**
   - 新增 `scripts/ai/bootstrap_models.sh` 根据 YAML 清单安装各模型依赖（含系统库、pip 包）。支持 `--models tft,patchtst` 参数组合安装。
3. **分钟级数据扩展**
   - `FeatureExtractor` 新增：`transform_static_features()`、`transform_patch_tensor()`、`transform_lob_tensor()`、`generate_calendar_features()`。
   - `DatasetManager` 增强：缓存 npz/Parquet、多模式导出（表格、补丁、LOB 张量），并在 `prepare_split` 中提供 `output_mode` 参数。
4. **训练阶段插件化**
   - 抽象 `PredictiveModelStage` 基类，统一加载数据、训练、写入 `TrainerArtifacts`。`Trainer.build_stage_definitions()` 根据 payload 配置动态组合阶段链。
   - 引入 `CombinationEngine`，在评估前对多模型输出执行 stacking/加权。
5. **评估与注册统一化**
   - `Evaluator` 新增 `evaluate_timeseries()`、`evaluate_classification()`、`evaluate_rl()`，汇总指标并映射到统一 schema。
   - `TrendModelRegistry` 记录 `model_family`、`dependency_versions`、`reward_config`、`ensemble_weights` 等 metadata。
6. **自动化脚本**
   - `scripts/ai/train_trend_model.py` 增加 `--model`、`--config`、`--self-check`、`--ensemble-config`。执行顺序：环境自检→数据校验→训练→评估→输出报告。
   - `scripts/ai/run_model_pipeline.py`：读取 YAML（安装→数据转换→训练→评估→注册→上线模拟），支持批量执行。
   - `scripts/deploy/deploy_registry_version.py`：推送选定版本到线上推理/回测服务，支持回滚。

## 3. 模块设计概览
| 模块 | 新增/修改内容 | 目标模型 |
| --- | --- | --- |
| `src/ai/data/feature_extractor.py` | 静态/日历特征、补丁化、LOB 张量、技术指标 | 全部 |
| `src/ai/data/dataset_manager.py` | 多格式缓存与导出、模式路由 | 全部 |
| `src/ai/training/trainer.py` | 插件化阶段、预测缓存、组合引擎 | 全部 |
| `src/ai/evaluation/evaluator.py` | 指标适配、metadata 扩展 | 全部 |
| `src/ai/registry/trend_model_registry.py` | 版本依赖记录、组合信息 | 全部 |
| `src/ai/timeseries/` | `tft.py`, `patchtst.py`, `nhits.py` | 时序预测 |
| `src/ai/finance_models/` | `deeplob.py`, `informer.py`, `autoformer.py`, `lightgbm_model.py` | 金融预测 |
| `src/ai/rl_agents/` | `finrl_adapter.py`, `rllib_apex.py`, `elegantrl_sac.py` | 强化学习 |
| `scripts/` | 安装/训练/部署脚本、数据验证增强 | 全部 |
| `docs/` | 方案、计划、操作手册 | 全部 |

## 4. 模型专项方案

### 4.1 Temporal Fusion Transformer (TFT)
- **总体特点**：结合 LSTM、注意力与静态/动态特征选择，适合分钟级多变量序列，具备可解释性。
- **安装流程**：
  1. 执行 `scripts/ai/bootstrap_models.sh --models tft`。
  2. 若 GPU 可用，验证 CUDA ≥11.8，安装 `torch==2.1.*` 与 `pytorch-lightning>=2.1`。
  3. 安装 `pytorch-forecasting`, `optuna`（超参搜索可选）。
- **配置文件**：在 `config/models/tft.yaml` 定义 `hidden_size`, `lstm_layers`, `attention_head_size`, `dropout`, `static_categoricals` 等。
- **数据转换**：
  - `FeatureExtractor.transform_static_features()` 生成交易对、交易所、行业等分类特征。
  - `generate_calendar_features()` 输出时间编码（分钟索引、节假日、会话标记）。
  - `DatasetManager.prepare_split(..., output_mode="tft")` 产出 `time_idx`, `group_id`, `target`, `known_covariates`。
- **训练流程**：
  1. `TFTStage` 读取配置，构造 Lightning `Trainer`（梯度裁剪、混合精度）。
  2. 在 `TrainerArtifacts.prediction_cache['tft']` 写入预测及置信区间。
  3. 将 `interpretation`（变量重要性、注意力）保存到 `artifacts/tft/<job_id>/interpretation.json`。
- **评估与上线**：
  - `Evaluator.evaluate_timeseries()` 计算 MAE、RMSE、MAPE、coverage。
  - metadata 写入 `static_features`, `attention_summary`, `training_epochs`。
  - 上线时可将预测作为先验供 RL 使用，或与其他模型组合。
- **优化策略**：
  - 与 Informer/Autoformer 互蒸馏（教师→学生）。
  - 置信区间驱动 RL 奖励中的风险惩罚。
  - Hyper-parameter tuning via Optuna，自动写回最佳配置。

### 4.2 PatchTST
- **特点**：基于补丁的 Transformer，有效处理长序列与高维特征。
- **安装**：`bootstrap_models.sh --models patchtst` 安装 `einops`, `tst`, `torchmetrics`。
- **配置**：`config/models/patchtst.yaml` 定义 `patch_len`, `stride`, `d_model`, `n_heads`, `target_length`。
- **数据转换**：`transform_patch_tensor()` 生成 `[batch, num_patches, patch_len, feature_dim]` 张量，支持资产/特征多路组合。
- **训练**：`PatchTSTStage` 构建 DataLoader，支持多步预测；将输出 `prediction`, `uncertainty` 写入 artifacts。
- **评估**：计算 sMAPE、Directional Accuracy、Prediction Variance；metadata 记录补丁参数。
- **优化**：
  - 与 BNN/LightGBM stacking，训练线性/GBM 二层模型。
  - 不确定度作为 RL 奖励惩罚项（风险暴露控制）。

### 4.3 N-HiTS
- **特点**：多分辨率残差架构，捕捉短期与长期周期。
- **安装**：`bootstrap_models.sh --models nhits` 安装 `gluonts`, `pytorch-forecasting`, `ujson`。
- **配置**：`config/models/nhits.yaml` 包含 `stack_types`, `pooling_kernel_sizes`, `n_blocks`, `n_layers`。
- **数据转换**：`FeatureExtractor.generate_multiresolution_series()` 输出日/周/小时特征；`DatasetManager` 缓存多尺度输入。
- **训练**：`NHitsStage` 对每个尺度训练 block，保存趋势/季节/残差。
- **评估**：统计每个分量的 MAPE、Energy Score；metadata 记录周期贡献。
- **优化**：周期分量作为 LightGBM 特征，或与 TFT 加权组合。

### 4.4 DeepLOB
- **特点**：CNN+Inception 结构，适用于 LOB 或高频 K 线聚合数据。
- **安装**：`bootstrap_models.sh --models deeplob` 安装 `numba`, `pyarrow`, `torchvision`。
- **配置**：`config/models/deeplob.yaml` 含 `depth_levels`, `time_steps`, `channels`, `conv_blocks`。
- **数据转换**：实现 `LOBBuilder` 将盘口/成交聚合成 `[channels, depth, time]` 张量；支持缺省情况下用分钟 K 线构造伪 LOB。
- **训练**：`DeepLOBStage` 输出买/卖/平概率；保存模型权重 (`state_dict.pt`) 与特征缩放参数。
- **评估**：Precision/Recall、F1、ROC-AUC、混淆矩阵；metadata 记录深度、滑动窗口。
- **优化**：与 LightGBM stacking；概率纳入 RL 状态；知识蒸馏给 PatchTST。

### 4.5 Informer / Autoformer
- **特点**：ProbSparse 注意力与趋势分解，适合长序列多资产预测。
- **安装**：`bootstrap_models.sh --models informer` 安装 `informer-pytorch`, `autoformer`, `torchdata`, `pytorch-lightning`。
- **配置**：`config/models/informer.yaml` 与 `autoformer.yaml` 定义 `seq_len`, `label_len`, `pred_len`, `factor`, `d_model`。
- **数据转换**：`FeatureExtractor.generate_multi_asset_matrix()` 输出多资产矩阵，结合 `FusionConfig` 注入新闻/宏观外生变量。
- **训练**：`InformerStage`/`AutoformerStage` 训练多步预测，保存 attention score heatmap。
- **评估**：MASE、Max Drawdown、Hit Rate、风险调整收益；metadata 记录 ProbSparse 采样率、趋势分量。
- **优化**：与 TFT 做知识蒸馏；attention 得分供 LightGBM 风险判别。

### 4.6 LightGBM 因子模型
- **特点**：结构化特征、训练快、易解释。
- **安装**：`bootstrap_models.sh --models lightgbm` 安装 `lightgbm`, `pandas`, `scikit-learn`。
- **配置**：`config/models/lightgbm.yaml` 包含 `num_leaves`, `learning_rate`, `feature_fraction`, `device`。
- **数据转换**：`FeatureExtractor` 输出技术指标/统计因子，`DatasetManager.export_split(..., format="parquet")` 供 LightGBM 训练。
- **训练**：`LightGBMStage` 使用 Dataset 字典（train/valid）训练 Booster，保存 `model.txt`、特征重要性。
- **评估**：AUC、KS、Top-K Recall、Feature Importance；metadata 记录阈值策略。
- **优化**：与深度模型 stacking；自动化特征选择、阈值校准。

### 4.7 FinRL (PPO/A2C)
- **特点**：成熟金融 RL 框架，支持分钟级策略学习。
- **安装**：`bootstrap_models.sh --models finrl` 安装 `FinRL`, `stable-baselines3`, `gymnasium`, `torch`。
- **环境构建**：`src/ai/rl_agents/finrl_adapter.py` 定义 `FinRLEnvironment`，状态包含价格、指标、模型组合概率；奖励 `r_t = pnl_t - fee_t - lambda * risk_t`。
- **训练流程**：`FinRLStage` 在 RL 阶段执行 PPO/A2C，保存策略参数（zip）与净值曲线。
- **评估与上线**：Sharpe、Max Drawdown、Calmar、Hit Rate；metadata 记录策略参数、奖励配置；上线脚本部署策略服务。
- **优化**：多策略集成（PPO+A2C），权重由回测表现决定。

### 4.8 RLlib APEX-DQN
- **特点**：分布式 DQN，适合离散动作高频交易。
- **安装**：`bootstrap_models.sh --models rllib_apex` 安装 `ray[rllib]`, `redis`, `pyarrow`。
- **环境构建**：`ApexDQNEnvironment` 兼容 Gymnasium，状态包含模型概率、LOB 特征、风险指标。
- **训练流程**：`ApexDQNStage` 在独立进程/集群运行，使用 Redis 经验回放；检查点保存在 `artifacts/apex/<job_id>/`。
- **评估**：Average Q-value、Reward、Policy Stability；metadata 记录优先级重放配置。
- **优化**：自适应探索率、目标网络软更新；与 FinRL 策略投票。

### 4.9 ElegantRL SAC
- **特点**：连续动作策略（仓位比例/杠杆），适合分钟级风险控制。
- **安装**：`bootstrap_models.sh --models elegantrl` 安装 `elegantrl`, `torch`, `numpy`。
- **环境构建**：`SACEnvironment` 状态包含收益、波动率、情绪指标；奖励 `r_t = pnl_t - lambda_vol * volatility_t - lambda_var * VaR_t`。
- **训练流程**：`ElegantRLStage` 训练 SAC，保存 actor/critic 参数与行动轨迹。
- **评估**：Sortino、Omega Ratio、平均仓位；metadata 记录风险参数。
- **优化**：与基线 RLAgent 组合；引入风险预估模型调整 lambda。

## 5. 组合与持续迭代策略
- **组合模型**：`CombinationEngine` 支持 stacking（线性/LGBM）、加权平均、投票；权重配置放在 `config/ensembles/*.yaml`。组合输出写入 RL 阶段输入，metadata 记录权重与训练数据范围。
- **自动化流程**：`run_model_pipeline.py` 解析 YAML，按顺序执行安装→数据校验→训练→评估→注册→上线模拟，输出 HTML 报告。
- **监控与回滚**：扩展训练事件为 Prometheus 指标，新增 `deploy_registry_version.py` 和 `rollback_model.py`。失败时通过 checkpoint 恢复。
- **文档与知识库**：在 `docs/` 新增操作手册（环境搭建、数据准备、模型训练、上线、回滚、常见问题）。

## 6. 风险与保障措施
- **数据质量风险**：引入分钟级统计对比、异常报警；任何指标超阈值自动阻断训练。
- **资源瓶颈**：环境自检评估显存与 CPU，自动调整批量或退化到 CPU；对 Ray/Redis 失败提供重试策略。
- **上线安全**：Registry 元数据记录依赖版本与 Git commit，实现快速回滚；上线前执行回测验证脚本。
- **持续迭代**：建立周度评估（回测、线上指标）流程，按指标调整组合权重或触发再训练。

## 7. Job Wizard 标签页设计
- **目标**：为运营/算法同学提供模型选择、配置、数据校验、训练评估的一站式向导，确保分钟级模型的上线流程可视化、可审计。

### 7.1 当前选中模型呈现
- **模型摘要卡片**：顶部固定展示当前选中模型，包含模型名称、模型家族（时序/因子/RL）、版本号、维护人、最近更新时间。
- **Metadata 面板**：右侧折叠面板列出 `TrendModelRegistry` 提供的核心元数据，包括：训练区间、输入特征列表、依赖版本、评估指标、默认训练阶段链、可复用的组合权重。支持点击跳转到对应配置文件或 artifact 下载链接。
- **模型切换**：通过下拉或搜索框选择其他模型时，摘要卡片与 Metadata 面板实时刷新；需要在 UI 中提示模型与模板的绑定关系以及最近一次成功训练作业。

### 7.2 模型维度的作业模板区分
- **模板矩阵**：中心区域展示按模型类型分组的训练模板（例如：`TFT-标准训练`、`PatchTST-长序列`、`DeepLOB-盘口增强`、`FinRL-PPO`）。每个模板卡片显示默认阶段链、超参配置摘要、预估资源需求。
- **模板适配提示**：当模板与当前模型不兼容（例如选择了 RL 模板但模型是时序预测）时，卡片置灰并给出禁用原因；反之若存在推荐模板则以高亮状态排序在前。
- **自定义模板入口**：提供「复制模板」功能，允许以当前模型默认模板为基准创建自定义 YAML，自动填入模型专属配置段落。

### 7.3 训练数据集规模预览
- **数据来源**：调用 `DatasetManager.preview_split()` 或预先缓存的统计文件（`artifacts/datasets/<symbol>/<interval>/summary.json`），读取训练/验证/测试集的样本数、时间跨度（起止时间、总时长）、特征维度、资产数量。
- **展示形式**：在 Job Wizard 底部添加「数据规模」卡片，以表格形式列出各数据集的样本数、窗口长度、时间范围，并在图表中用条形图对比样本比例。支持鼠标悬停查看分钟粒度的缺失值率、异常点数量。
- **刷新逻辑**：当用户调整交易对、时间范围或窗口长度参数时，自动触发预览刷新，并在请求过程中展示加载状态与历史统计的时间戳。

### 7.4 训练时间估算逻辑
- **数据指标输入**：基于数据规模预览结果、模型默认批量大小、GPU/CPU 配置（来自环境自检报告）、阶段耗时基线（存于 `config/training_profiles/<model>.yaml`）。
- **估算流程**：
  1. 根据样本数与批量大小估算每阶段迭代次数；
  2. 结合历史基线（例如单迭代耗时、阶段初始化耗时）计算阶段耗时；
  3. 若检测到启用超参搜索或多 GPU，则应用调整系数；
  4. 汇总得出总训练时间，附带置信区间（±15%）。
- **展示形式**：在模板卡片下方展示「预计训练时间」徽标，进入配置详情后提供甘特图式的阶段耗时拆分。若估算结果高于阈值（例如 >6 小时），提示用户考虑缩短窗口或启用分布式资源。
- **数据更新**：训练完成后将实际耗时写回 `TrendModelRegistry` 或训练日志，作为下次估算的基线；Job Wizard 在加载时同步最新基线数据，并标记基线更新时间。
