# 趋势概率预测策略系统开发计划

> 面向开发团队的可执行指南。本文整合《趋势概率预测策略系统设计》的要求，对应到仓库当前代码结构，分阶段列出需要新增或修改的模块、具体到文件/类/方法级别的详细设计、配置项、联动依赖以及验证方案。跟随文档即可在不查阅原设计文档的前提下完成端到端的开发、测试与上线。

---

## 阶段 0：准备与基线校验（预估 1～2 人日）

### 步骤 0.1：仓库结构与依赖确认
- **目标**：了解现有数据源、策略框架、优化器服务，为后续扩展定位具体代码位置。
- **操作清单**：
  1. 阅读 `README.md`、`docs/optimizer_service/optimizer_service_architecture.md`、`docs/strategy/strategy_module.md`，了解 Optimizer 服务、策略服务、市场数据服务之间的依赖链路。
  2. 打开 `src/strategies/templates.py`、`src/strategies/dom_strategy.py`，记录策略生命周期回调（`on_start`、`on_market_event`、`generate_orders`）的调用顺序；标记风险管理接口（`StrategyRiskManager`, `ProtectiveStopHandler`）。
  3. 在 `src/optimizer_service/` 搜索 `handle_queue_message`、`OptimizerJobRequest` 等入口，确认任务调度与结果持久化结构。
  4. 在 `src/market_data/` 中定位历史行情加载逻辑（如 `HistoricalDataProvider`），确认后续数据模块可以直接复用的接口。
- **配置**：创建隔离虚拟环境，安装现有 `requirements.txt` 中依赖。
- **验证**：运行 `pytest -k "strategy or optimizer"`，确保基线功能稳定，为后续新增测试提供参照。

### 步骤 0.2：新增依赖规划
- **目标**：为 PyTorch、贝叶斯神经网络、强化学习、卡尔曼滤波等模块引入依赖并评估兼容性。
- **操作清单**：
  1. 在 `requirements.txt` 末尾新增：
     ```
     torch==<选定版本>
     pandas>=1.5
     numpy>=1.24
     filterpy>=1.4  # 若计划使用 FilterPy 实现卡尔曼滤波
     scikit-learn>=1.2  # 供特征标准化与评估指标使用
     ```
  2. 若部署依赖 GPU，在 `docker/optimizer/Dockerfile`、`docker/strategy/Dockerfile` 中替换基础镜像为 `nvidia/cuda:<version>-runtime-ubuntuXX.YY`，并在 `requirements.txt` 中指定 `torch==<cuda 版本>`。
  3. 在 `config/optimizer_service.yml` 与 `config/strategy_service.yml` 添加占位键：
     ```yaml
     trend_model:
       model_storage_root: "/var/lib/algo-trader/models"
       default_symbol: "BTCUSDT"
       default_timeframe: "1m"
       default_training:
         lookback_days: 60
         label_horizon_minutes: 5
         bnn:
           hidden_sizes: [128, 128]
           dropout: 0.2
         rl:
           algorithm: "dqn"
           gamma: 0.98
           replay_buffer_size: 200000
     ```
- **验证**：
  - 本地执行 `pip install -r requirements.txt`（或 `poetry install`）。
  - 如使用容器，运行 `docker build -f docker/optimizer/Dockerfile .`，确保镜像构建成功。

---

## 阶段 1：数据与特征处理（预估 4～5 人日）

### 步骤 1.1：构建数据访问骨架
- **目标**：创建 `DatasetManager`，负责从历史行情源读取原始数据、切分训练/验证/测试集，向后续模型训练提供批量数据。
- **新增/修改文件**：
  - `src/ai/trend_probability/__init__.py`
  - `src/ai/trend_probability/data/__init__.py`
  - `src/ai/trend_probability/data/dataset_manager.py`
- **详细设计**：
  1. 在 `dataset_manager.py` 中定义数据类：
     ```python
     @dataclass
     class DatasetSplit:
         name: Literal["train", "validation", "test"]
         start: datetime
         end: datetime
         parquet_path: Path
         dom_cache_path: Path
     ```
  2. `DatasetManager` 初始化参数：`market_data_provider: HistoricalDataProvider`、`cache_root: Path`、`symbol: str`、`timeframe: str`、`dom_depth: int`。
  3. 方法实现细节：
     - `load_data(start: datetime, end: datetime, allow_gap_fill: bool = True) -> pd.DataFrame`：
       - 优先检查 `cache_root / symbol / timeframe / bars.parquet` 是否存在所需时间段；
       - 如缓存缺失，调用 `market_data_provider.fetch_bars(symbol, start, end, timeframe)`；若 `allow_gap_fill=False` 则抛出 `DataGapError`；
       - 将结果写入缓存并返回包含时间索引的 DataFrame（列：`open`, `high`, `low`, `close`, `volume`）。
     - `load_dom_snapshots(start, end) -> pd.DataFrame`：对接 L2/L3 档位，DataFrame 列为 `bid_price_i`, `bid_size_i`, `ask_price_i`, `ask_size_i`；缺失时调用 `market_data_provider.fetch_orderbook`。
     - `split(train_ratio: float, val_ratio: float, test_ratio: float | None = None, chronological: bool = True) -> dict[str, DatasetSplit]`：
       - 若 `chronological=True`，按时间先后分段；否则随机打乱后切分，确保滑窗不会跨 split。
       - 将每个 split 数据导出到 `cache_root / symbol / timeframe / {split}.parquet`；DOM 数据对应 `{split}_dom.parquet`。
     - `iter_batches(split: DatasetSplit, batch_size: int, sequence_length: int, shuffle: bool, device: torch.device)`：
       - 使用 `pyarrow` 读取 parquet，构造 `(features, labels)` 张量批次；
       - 内部调用 `FeatureExtractor.extract_sequence_features`；
       - 支持 `prefetch_factor` 参数，在 GPU 训练时通过多进程 DataLoader 加速。
     - `build_replay_buffer(split: DatasetSplit, reward_builder: Callable)`：
       - 将滑窗序列转换为强化学习经验元组 `(state, action, reward, next_state, done)`，写入 `ReplayBuffer`。
- **交互点**：`DatasetManager` 与 `FeatureExtractor` 紧耦合，需在下一步中实现后注入。
- **测试设计**：
  - `tests/ai_predicting_model/test_dataset_manager.py`
    - Case1：构造 120 条 K 线数据，验证缓存加载与时间切分；
    - Case2：缺失缓存时 mock `HistoricalDataProvider.fetch_bars` 返回数据，断言缓存文件被写入；
    - Case3：`iter_batches` 返回形状 `(batch_size, sequence_length, feature_dim)`；
    - Case4：当 `allow_gap_fill=False` 且数据缺失时抛出异常。

### 步骤 1.2：实现特征提取管线
- **目标**：将 DOM + K 线数据转换为模型训练所需的定长张量，并生成监督标签/强化学习奖励。
- **新增文件**：`src/ai/trend_probability/data/feature_extractor.py`
- **详细设计**：
  1. 类结构：
     ```python
     class FeatureExtractor:
         def __init__(self, feature_config: FeatureConfig, scaler: Optional[sklearn.BaseEstimator] = None):
             self.feature_config = feature_config
             self.scaler = scaler or StandardScaler()
             self.dom_processor = DOMAnalyticsProcessor(depth=feature_config.dom_depth)
             self.tech_indicator_engine = TechnicalIndicatorEngine(feature_config.indicators)
     ```
  2. 关键方法：
     - `extract_features(bars: pd.DataFrame, dom: pd.DataFrame) -> pd.DataFrame`：
       - 逐行调用 `dom_processor.update(snapshot)` 计算 OFI、OBI、买卖盘不平衡、撤单率、价差；
       - 通过 `tech_indicator_engine` 计算移动平均、波动率、成交量变化；
       - 将特征列合并后，按配置执行标准化或对数变换；返回带时间索引的特征 DataFrame。
     - `build_label(close_series: pd.Series, horizon: timedelta, label_type: Literal["binary", "multi", "regression"]) -> pd.Series`：
       - 未来 `horizon` 内高低点 vs 当前收盘计算收益率；
       - `binary`：收益率 > `feature_config.target.up_threshold` 记 1，< `down_threshold` 记 -1，其余 0；
       - `regression`：直接返回未来收益率。
     - `extract_sequence_features(sequence_length: int, bars: pd.DataFrame, dom: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]`：
       - 滑动窗口遍历特征与标签，忽略含缺失值的窗口；
       - 返回 `(features_array, labels_array)`，其中 `features_array.shape=(num_samples, sequence_length, feature_dim)`。
     - `update_features(snapshot: DOMSnapshot, bar: BarData) -> torch.Tensor`：
       - 用于实时推理；维护固定长度双端队列存储最近 `sequence_length` 个特征；
       - 输出最新状态张量供策略调用。
  3. `FeatureConfig` 数据类（可放在同文件或 `config.py`）：包含 `dom_depth`, `indicators`, `target`, `scaler_type`, `sequence_length` 等字段。
- **测试设计**：
  - `tests/ai_predicting_model/test_feature_extractor.py`
    - 构造静态 DOM/K 线数据，断言 OFI、价差等计算结果与手工计算一致；
    - 测试 `build_label` 在不同 `label_type` 下的输出；
    - `extract_sequence_features` 输出长度与标签对齐；
    - `update_features` 连续调用后返回 tensor 长度恒定。
  - 集成测试 `tests/ai_predicting_model/test_dataset_feature_integration.py`：结合 `DatasetManager.iter_batches`，验证批次可直接喂给 PyTorch。

### 步骤 1.3：引入卡尔曼滤波引擎
- **目标**：根据设计文档的状态空间模型，对趋势强度与噪声进行滤波，作为附加特征与奖励信号。
- **新增文件**：`src/ai/trend_probability/data/kalman.py`
- **详细设计**：
  1. 定义状态模型：
     - 状态向量 `x_t = [trend_strength_t, trend_velocity_t]^T`
     - 状态转移矩阵 `F = [[1, Δt], [0, 1]]`
     - 观测模型 `z_t = H x_t + v_t`，其中 `H = [1, 0]`
     - 过程噪声协方差 `Q`、观测噪声协方差 `R` 从配置读取。
  2. `KalmanFilterEngine` 方法：
     - `initialize(initial_state: np.ndarray, initial_covariance: np.ndarray)`：设置初始状态；
     - `filter_step(observation: float, dt: float) -> KalmanState`：执行预测→更新流程，并返回包含 `state_mean`, `state_covariance`, `trend_strength`, `trend_confidence` 的数据类；
     - `smooth(observations: Sequence[float], dt: float) -> list[KalmanState]`：批量后向平滑，供离线特征扩充；
     - `attach_to_feature_extractor(extractor: FeatureExtractor)`：注册回调，在 `extract_features` 结束后注入 `trend_strength`, `trend_confidence` 两列。
- **测试设计**：
  - `tests/ai_predicting_model/test_kalman_filter_engine.py`
    - 输入已知线性趋势序列，断言滤波后的 `trend_strength` 与真实值误差在阈值内；
    - 测试 `smooth` 输出长度与输入一致；
    - 验证当观测噪声增大时，`trend_confidence` 下降。
  - `tests/ai_predicting_model/test_feature_kalman_integration.py`：调用 `FeatureExtractor.extract_features` 后检查新增列。

---

## 阶段 2：模型实现（预估 5～6 人日）

### 步骤 2.1：贝叶斯神经网络封装
- **目标**：实现趋势概率预测主模型，输出上涨/下跌概率及置信区间。
- **新增文件**：
  - `src/ai/trend_probability/models/__init__.py`
  - `src/ai/trend_probability/models/bnn.py`
- **详细设计**：
  1. 在 `bnn.py` 定义：
     ```python
     class BNNWrapper(nn.Module):
         def __init__(self, config: BNNConfig, input_dim: int):
             super().__init__()
             layers = []
             prev_dim = input_dim
             for hidden_dim in config.hidden_sizes:
                 layers.append(nn.Linear(prev_dim, hidden_dim))
                 layers.append(nn.ReLU())
                 layers.append(nn.Dropout(config.dropout))
                 prev_dim = hidden_dim
             self.feature_extractor = nn.Sequential(*layers)
             self.mean_head = nn.Linear(prev_dim, config.output_dim)
             self.log_var_head = nn.Linear(prev_dim, config.output_dim)
     ```
  2. 关键方法：
     - `forward(x: torch.Tensor, samples: int = 1) -> torch.Tensor`：在训练时使用 `F.dropout` 保持随机性；当 `samples>1` 时重复前向传播并堆叠结果。
     - `predict_distribution(x: torch.Tensor, samples: int = 100) -> tuple[torch.Tensor, torch.Tensor]`：返回均值、方差；方差需结合 `log_var_head` 与 Monte Carlo 方差。
     - `predict_probability(features: torch.Tensor, samples: int = 100) -> dict[str, torch.Tensor]`：将均值通过 `torch.softmax` 转换为上涨/下跌概率，附带置信区间 `[μ ± z * σ]`。
     - `train_step(batch: Batch, optimizer: torch.optim.Optimizer, criterion: Callable) -> TrainingMetrics`：
       - 执行前向传播、计算损失（交叉熵 + KL 正则），
       - 记录 `loss`, `accuracy`, `nll`。
     - `save_state(path: Path, metadata: dict)` / `load_state(path: Path)`：使用 `torch.save` 保存 `state_dict`、`config`、特征归一化参数。
  3. `BNNConfig` 字段：`hidden_sizes`, `dropout`, `output_dim`, `kl_weight`, `learning_rate`, `max_epochs`, `early_stop_patience`。
- **测试设计**：
  - `tests/ai_predicting_model/test_bnn_wrapper.py`
    - 使用固定随机种子，验证 `predict_distribution` 在重复调用时的均值差异 < ε；
    - 训练若干步后损失下降；
    - `save_state`/`load_state` 后预测结果一致。

### 步骤 2.2：强化学习决策网络
- **目标**：结合 BNN 输出的不确定性，给出买入/卖出/观望决策。
- **新增文件**：`src/ai/trend_probability/models/rl.py`
- **详细设计**：
  1. `RLModel` 支持 DQN：
     - 属性：`policy_net`, `target_net`, `optimizer`, `gamma`, `epsilon_schedule`, `uncertainty_threshold`。
     - `select_action(state, uncertainty: float) -> int`：当 `uncertainty > threshold` 时增加探索概率；返回枚举值 `{0: HOLD, 1: LONG, 2: SHORT}`。
     - `optimize_model(batch: ReplayBatch) -> dict[str, float]`：计算 TD 目标 `r + gamma * max_a' Q_target(s', a')`，回传梯度；
     - `update_target_network()`：按间隔同步参数。
  2. `ReplayBuffer`：环形队列实现，字段 `capacity`, `position`, `push`, `sample`。
  3. 联动：提供 `integrate_bnn(bnn: BNNWrapper)` 方法，在 `select_action` 时参考 `bnn.predict_probability` 输出调整阈值；在联合训练阶段调用 `bnn.train_step`。
- **测试设计**：
  - `tests/ai_predicting_model/test_rl_model.py`
    - 构造简单随机游走环境，执行 100 步训练后，Q 值随时间提升；
    - 验证 `update_target_network` 正确同步参数。
  - `tests/ai_predicting_model/test_rl_bnn_integration.py`
    - 使用 mock BNN 输出高不确定度，检查 `select_action` 更倾向于 `HOLD`；
    - 当不确定度低且上涨概率高于阈值时返回 `LONG`。

### 步骤 2.3：模型配置与序列化
- **目标**：集中管理超参数、默认路径、序列化逻辑。
- **新增文件**：`src/ai/trend_probability/models/config.py`
- **详细设计**：
  1. 定义 `@dataclass class BNNConfig`, `RLConfig`, `TrainingScheduleConfig`, `FeatureConfig`，提供 `from_settings(settings)` 类方法从 `config/*.yml` 中解析。
  2. 实现 `to_dict()`、`validate()`，检查隐藏层数、学习率、阈值合法性。
  3. 在 `__init__.py` 暴露 `BNNConfig`, `RLConfig`，供 Trainer 导入。
- **测试设计**：
  - `tests/ai_predicting_model/test_model_config.py`
    - 从示例 YAML 加载配置，断言字段值；
    - 对非法配置（如 `dropout <0`）抛出 `ValueError`。

---

## 阶段 3：训练与评估管线（预估 5 人日）

### 步骤 3.1：训练器实现
- **目标**：串联数据加载、BNN/RL 两阶段训练、模型保存、进度上报。
- **新增文件**：`src/ai/trend_probability/training/trainer.py`
- **详细设计**：
  1. 类结构：
     ```python
     class Trainer:
         def __init__(self, dataset_manager: DatasetManager, feature_extractor: FeatureExtractor,
                      bnn: BNNWrapper, rl_model: RLModel, config: TrainingScheduleConfig,
                      progress_reporter: Optional[ServiceProgressReporter] = None):
             ...
     ```
  2. 核心方法：
     - `start_training(task: TrainingTask) -> TrainingResult`：
       - 校验任务参数（标的、时间范围、超参覆盖）；
       - 调用 `_train_bnn`、`_train_rl`、`_evaluate` 三个阶段，每阶段记录开始/结束时间；
       - 保存最佳模型到本地临时目录，返回结果对象。
     - `_train_bnn(split: DatasetSplit)`：
       - 遍历 `iter_batches(split, config.batch_size, sequence_length, shuffle=True)`；
       - 按 `config.bnn.max_epochs` 训练，基于验证集早停；
       - 每个 epoch 调用 `progress_reporter.publish(stage="bnn", metrics=...)`。
     - `_train_rl(split: DatasetSplit)`：
       - 使用 `DatasetManager.build_replay_buffer` 构建经验；
       - 按 episode（单日数据）循环，从 BNN 预测获得奖励基准；
       - 每 N 步更新 target 网络。
     - `_evaluate(test_split: DatasetSplit)`：调用 `Evaluator.evaluate_model`。
     - `resume_from_checkpoint(path: Path)`：加载中断训练的状态，包括 BNN/RL 参数、优化器状态、随机种子。
- **测试设计**：
  - `tests/ai_predicting_model/test_trainer_flow.py`
    - 使用假数据和轻量模型（隐藏层尺寸 4），验证阶段顺序、早停逻辑；
    - Mock `ServiceProgressReporter`，断言回调次数。
  - `tests/optimizer_service/test_training_progress_reporter.py` 扩展覆盖新的 stage 名称。

### 步骤 3.2：评估模块
- **目标**：在训练完成后生成指标报告，并与基准策略对比。
- **新增文件**：`src/ai/trend_probability/training/evaluator.py`
- **详细设计**：
  1. `EvaluationReport` 数据类字段：`accuracy`, `precision`, `recall`, `auc`, `annual_return`, `max_drawdown`, `sharpe`, `sortino`, `hit_ratio`, `avg_trade_return`。
  2. 方法：
     - `evaluate_model(model_bundle: ModelBundle, dataset: DatasetSplit) -> EvaluationReport`：
       - 使用 `DatasetManager.iter_batches` 获取特征；
       - `model_bundle` 包含 BNN、RLModel、特征归一化参数；
       - 计算分类指标与收益指标（基于 RL 动作驱动的虚拟交易回测）。
     - `compare_to_baseline(report: EvaluationReport, baseline_id: str, dataset: DatasetSplit) -> BaselineComparison`：
       - 从 `ModelRegistry` 读取基线模型评估结果，输出差异（绝对值与百分比）。
     - `persist_report(model_registry: ModelRegistry, metadata: dict)`：将指标写入数据库，生成 `model_version_id`。
- **测试设计**：
  - `tests/ai_predicting_model/test_evaluator.py`
    - 使用固定收益曲线模拟，检查夏普、最大回撤计算；
    - 验证报告序列化 JSON 与数据库 schema 匹配。
  - `tests/ai_predicting_model/test_evaluator_baseline.py`
    - 构造基线报告，确保差异计算正确。

### 步骤 3.3：训练脚本与 CLI
- **目标**：提供命令行入口方便本地调试与运维触发。
- **新增文件**：`scripts/train_trend_model.py`
- **详细设计**：
  - 使用 `argparse` 参数：`--symbol`, `--start`, `--end`, `--timeframe`, `--config`, `--output-dir`, `--use-gpu`。
  - 脚本流程：解析配置 → 初始化 `DatasetManager`/`FeatureExtractor`/`BNN`/`RLModel` → 调用 `Trainer.start_training` → 将模型与报告保存到 `--output-dir`。
  - 日志：通过 `logging` 输出阶段时间、指标。
- **测试设计**：
  - `tests/scripts/test_train_trend_model_cli.py`
    - 使用 pytest `tmp_path` 提供小数据集，运行脚本 `--max-epochs 1`；
    - 检查退出码为 0，输出目录包含 `model.pt`, `evaluation.json`。

---

## 阶段 4：模型注册与服务接口（预估 3～4 人日）

### 步骤 4.1：模型注册中心
- **目标**：实现模型版本管理、持久化存储，支撑部署/回滚流程。
- **新增/修改文件**：
  - `src/ai/trend_probability/registry.py`
  - `src/database/model_registry_repository.py`
  - 数据库迁移脚本（例如 `migrations/2024XXXX_add_trend_model_registry.py`）
- **详细设计**：
  1. 数据表结构 `trend_model_registry`：字段 `id`, `strategy_name`, `version`, `status`, `file_path`, `config_json`, `metrics_json`, `created_at`, `activated_at`, `notes`。
  2. `ModelRegistry` 方法：
     - `register_model(bundle: ModelBundle, report: EvaluationReport, task: TrainingTask) -> ModelRecord`
       - 创建版本号 `yyyyMMddHHmmss`；
       - 保存文件到 `{model_storage_root}/{strategy_name}/{version}/bnn.pt`、`rl.pt`、`feature_config.json`；
       - 写入数据库记录并返回。
     - `list_models(strategy_name: str, status: Optional[str]) -> list[ModelRecord]`
     - `get_model(model_id: UUID) -> ModelRecord`
     - `activate_model(model_id: UUID)`：将状态更新为 `active`，对同策略其他版本设为 `archived`，并在文件夹下创建软链接 `active/bnn.pt`。
     - `archive_model(model_id: UUID)`：仅更新状态。
  3. `ModelRecord` 数据类：包含 `model_path`, `config`, `metrics`, `status`。
- **测试设计**：
  - `tests/ai_predicting_model/test_model_registry_repository.py`
    - 使用 sqlite 内存数据库验证 CRUD、状态唯一性。
  - `tests/ai_predicting_model/test_model_registry_storage.py`
    - 在临时目录创建文件，调用 `register_model`，断言目录结构与软链接存在。

### 步骤 4.2：策略/优化器 API
- **目标**：提供模型列表、激活、部署接口，供前端与运维使用。
- **新增/修改文件**：
  - `src/strategy/routes/models.py`（新增 FastAPI 路由）
  - `src/strategy/routes/__init__.py`（导入新路由）
  - `src/strategy/resources.py`（依赖注入 ModelRegistry）
  - `src/optimizer_service/routes/tasks.py`（增加训练提交接口）
- **详细设计**：
  1. Strategy 服务路由：
     - `GET /models/trend-probability`：返回 `ModelRecord` 列表，包含评估指标、训练时间、当前是否激活。
     - `POST /models/trend-probability/{model_id}/activate`：调用 `ModelRegistry.activate_model`，返回新的激活状态。
     - `POST /models/trend-probability/{model_id}/deploy`：触发策略服务加载模型（见阶段 6），返回部署结果。
  2. Optimizer 服务路由：
     - `POST /optimizer/model-training`：接收 `ModelTrainingSubmission`（包含数据范围、超参覆盖、备注），创建 `OptimizerJob`。
  3. FastAPI 依赖：在 `StrategyServiceResources` 中新增 `get_model_registry()` 工厂，并在路由函数中注入。
- **测试设计**：
  - `tests/strategy/test_model_routes.py`
    - 使用 `TestClient` 调用 GET/POST，mock `ModelRegistry`；
    - 验证权限错误、模型不存在时返回正确状态码。
  - `tests/optimizer_service/test_training_route.py`
    - 调用 POST，断言队列入队函数被触发。

---

## 阶段 5：Optimizer 服务训练调度（预估 3 人日）

### 步骤 5.1：任务与 schema 扩展
- **目标**：让 Optimizer 服务能描述趋势模型训练任务。
- **修改文件**：`src/optimizer_service/models.py`, `src/optimizer_service/schemas.py`, `src/optimizer_service/repository.py`
- **详细设计**：
  1. 在 `OptimizerJobRequest` 中新增字段：`job_type: Literal["parameter_optimization", "trend_model_training"]`，默认 `parameter_optimization`。
  2. 新建 `ModelTrainingSubmission`（Pydantic 模型）字段：`symbol`, `timeframe`, `start`, `end`, `sequence_length`, `label_horizon`, `bnn_config`, `rl_config`, `notes`。
  3. 在数据库层增加列 `job_type`, `payload_json`，存储训练参数。
- **测试设计**：
  - `tests/optimizer_service/test_training_submission_schema.py`
    - 校验日期范围、时间框架枚举；
    - 不填写必要字段时报错。

### 步骤 5.2：Worker 调度训练
- **目标**：在 Optimizer Worker 中根据任务类型调用 Trainer 并持久化结果。
- **修改文件**：
  - `src/optimizer_service/service.py`
  - `src/optimizer_service/worker.py`
- **详细设计**：
  1. 在 `handle_queue_message`（或 `run_job`）中：
     ```python
     if job.job_type == JobType.TREND_MODEL_TRAINING:
         training_task = TrainingTask.from_submission(job.payload)
         trainer = TrendTrainingEngine.build_from_settings(settings)
         result = trainer.start_training(training_task)
         model_record = model_registry.register_model(result.model_bundle, result.evaluation, training_task)
         repository.update_job_success(job.id, result_summary=result.to_dict(), model_id=model_record.id)
     else:
         # 保留原有优化逻辑
     ```
  2. 捕获异常，调用 `repository.update_job_failure(job.id, error_message)`。
  3. 将训练进度通过 `_ServiceProgressReporter` 推送到 Redis 通道 `optimizer:trend-training:<job_id>`。
- **测试设计**：
  - `tests/optimizer_service/test_training_job_flow.py`
    - 使用内存队列模拟任务，mock `Trainer` 返回固定结果；
    - 验证 job 状态从 `pending` → `running` → `success`，并写入 `model_id`。
  - `tests/optimizer_service/test_training_job_failure.py`
    - 模拟 `Trainer` 抛出异常，确认 job 被标记为失败。

### 步骤 5.3：命令行/运维工具
- **目标**：便于运维排查与手工触发训练。
- **新增文件**：`scripts/optimizer_trend_cli.py`
- **详细设计**：
  - 命令 `python scripts/optimizer_trend_cli.py submit --symbol BTCUSDT --start 2023-01-01 --end 2023-03-01`
  - 内部调用 Optimizer 服务 REST API；支持 `--watch` 选项轮询进度。
- **测试设计**：
  - `tests/scripts/test_optimizer_trend_cli.py`：使用 `responses` 或 `requests-mock` 模拟 API，验证命令输出。

---

## 阶段 6：策略服务与实时推理（预估 5 人日）

### 步骤 6.1：策略模板实现
- **目标**：实现 `TrendProbabilityStrategy`，实时读取市场数据、调用模型预测、生成订单。
- **新增文件**：`src/strategies/trend_probability.py`
- **详细设计**：
  1. 类定义：
     ```python
     class TrendProbabilityStrategy(StrategyTemplate):
         strategy_name = "trend-probability"

         def __init__(self, resources: StrategyServiceResources, settings: TrendStrategySettings):
             super().__init__(resources)
             self.settings = settings
             self.feature_extractor = resources.feature_extractor_factory(settings.feature_config)
             self.kalman_engine = resources.kalman_factory(settings.kalman_config)
             self.model_bundle = None
     ```
  2. 生命周期方法：
     - `on_start(self)`：
       - 调用 `resources.model_registry.current_active("trend-probability")` 获取最新模型；
       - 读取 `model_bundle`（BNN、RL、scaler、feature_config）；
       - 初始化风险管理器参数（最大仓位、止损、止盈）；
       - 注册市场数据订阅（L2 DOM + K线）。
     - `on_market_event(self, event: MarketDataEvent)`：
       - 若为 K 线事件，更新 `FeatureExtractor.update_features`；
       - 若 DOM 更新达到采样间隔，调用 `KalmanFilterEngine.filter_step`；
       - 将组合状态张量传入 `RLModel.select_action`，获取动作及信心度；
       - 将动作转换为目标仓位，记录在内部状态机。
     - `generate_orders(self) -> list[OrderSubmissionRequest]`：
       - 根据当前目标仓位与持仓差异生成市价或限价订单；
       - 调用 `StrategyRiskManager.validate_order` 确认风险约束。
     - `load_model(self, model_id: UUID)`：支持热更新，重新加载 `model_bundle`。
  3. 其他辅助：
     - `log_decision`：结构化记录动作、概率、置信区间、风险参数，用于调试。
     - `export_state`：提供状态查询接口给监控。
- **测试设计**：
  - `tests/strategy/test_trend_probability_strategy.py`
    - 使用 `StrategyRunner` 搭配 mock 市场数据流，断言策略在上涨趋势时下达买单；
    - 验证风险管理被调用，异常时不下单。
  - `tests/strategy/test_model_hot_swap.py`
    - 模拟 API 调用 `load_model`，验证热更新成功。

### 步骤 6.2：资源注册与订阅管理
- **目标**：确保策略服务在启动时正确注册新策略并建立数据订阅。
- **修改文件**：`src/strategy/resources.py`
- **详细设计**：
  1. 在 `StrategyServiceResources.__init__` 中新增属性 `feature_extractor_factory`, `kalman_factory`, `model_registry`。
  2. 更新 `initialise` 函数：
     ```python
     def initialise(...):
         resources.register_strategy_template(TrendProbabilityStrategy)
         resources.subscribe_market_data(
             strategy_name="trend-probability",
             channels=[DOMChannel(symbol=settings.symbol, depth=settings.dom_depth),
                       KlineChannel(symbol=settings.symbol, timeframe=settings.timeframe)]
         )
     ```
  3. 添加 `load_active_trend_model()`：在服务启动时预加载当前激活模型到内存。
- **测试设计**：
  - `tests/strategy/test_resources_register_trend_strategy.py`
    - 断言模板注册、订阅列表包含新策略；
    - 验证 `load_active_trend_model` 被调用。

### 步骤 6.3：策略部署 API 与事件广播
- **目标**：通过 API 触发模型部署，通知相关服务。
- **修改文件**：`src/strategy/routes/__init__.py` 或新增 `routes/deployment.py`
- **详细设计**：
  1. 新增接口 `POST /strategies/trend-probability/models/{model_id}/deploy`：
     - 校验模型存在且状态为 `active`；
     - 调用 `StrategyManager.reload_strategy("trend-probability", model_id)`；
     - 广播事件到 Redis `strategy:deployment` 通道，内容包括 `model_id`, `version`, `timestamp`。
  2. GET 接口 `GET /strategies/trend-probability/status`：返回当前模型版本、最近一次信号时间、持仓信息。
- **测试设计**：
  - `tests/strategy/test_strategy_model_deployment.py`
    - Mock `StrategyManager.reload_strategy`，调用 API，检查返回 202/200；
    - 验证 Redis 发布函数被调用（可用 mock）。

---

## 阶段 7：配置、部署、监控（预估 3 人日）

### 步骤 7.1：配置类更新
- **目标**：将新配置注入服务 Settings，支持环境变量覆盖。
- **修改文件**：
  - `src/settings/optimizer.py`（或相应 settings 文件）
  - `src/settings/strategy.py`
- **详细设计**：
  1. 在 Optimizer 设置类中添加：
     ```python
     class TrendTrainingSettings(BaseSettings):
         model_storage_root: Path
         default_symbol: str
         default_timeframe: str
         default_training: TrainingScheduleConfig
     ```
  2. 在 Strategy 设置类中添加 `TrendStrategySettings`，包括风控参数（`max_position`, `max_daily_loss`, `probability_thresholds`）。
  3. 映射环境变量（如 `TREND_MODEL_STORAGE_ROOT`）。
- **测试设计**：
  - `tests/settings/test_trend_settings.py`
    - 使用 `monkeypatch` 设置环境变量，确认解析正确；
    - 验证缺少必要变量时报错。

### 步骤 7.2：容器与部署脚本
- **目标**：确保 Optimizer/Strategy 容器具备训练/推理依赖与共享卷。
- **修改文件**：`docker-compose.yml`, `docker/optimizer/Dockerfile`, `docker/strategy/Dockerfile`
- **详细设计**：
  1. 在 Compose 中新增共享卷：
     ```yaml
     volumes:
       trend_models:
     services:
       optimizer:
         volumes:
           - trend_models:/var/lib/algo-trader/models
       strategy:
         volumes:
           - trend_models:/var/lib/algo-trader/models:ro
     ```
  2. 添加健康检查脚本 `scripts/healthcheck_trend_strategy.sh`，检测模型是否加载、Redis 连接正常。
- **测试设计**：
  - 运行 `docker-compose up -d optimizer strategy`，使用 `docker compose ps` 确认健康状态。
  - 编写 `tests/scripts/test_trend_healthcheck.py`，模拟成功/失败场景。

### 步骤 7.3：监控与日志
- **目标**：采集训练耗时、推理延迟、不确定度分布等关键指标。
- **修改文件**：
  - `src/metrics/__init__.py`（注册新指标）
  - `src/ai/trend_probability/training/trainer.py`、`src/strategies/trend_probability.py`（埋点）
- **详细设计**：
  1. 定义 Prometheus 指标：
     - `trend_training_epoch_duration_seconds`（Histogram）
     - `trend_strategy_signal_probability`（Histogram with labels `direction`）
     - `trend_strategy_uncertainty`（Summary）
  2. 在 Trainer 每个阶段记录耗时；在策略每次决策时记录概率与不确定度。
  3. 日志：使用结构化 JSON，字段包括 `stage`, `symbol`, `probability`, `action`, `confidence`。
- **测试设计**：
  - `tests/metrics/test_trend_metrics.py`：使用 Prometheus 测试客户端断言指标注册。
  - `tests/strategy/test_trend_logging.py`：通过 `caplog` 验证日志内容。

---

## 阶段 8：文档、交付与协同（预估 2 人日）

### 步骤 8.1：技术文档与知识转移
- **目标**：沉淀训练/部署流程，确保团队成员易于上手。
- **任务**：
  1. 更新 `docs/ai_predicting_model/training_pipeline.md`：包含数据准备命令、训练 CLI 示例、模型评估样例。
  2. 在 `docs/strategy/trend_probability_strategy.md` 描述策略架构、输入输出、风险控制逻辑。
  3. 在 `README.md` 加入“趋势概率策略”章节，列出启动命令与 API 列表。
- **验证**：组织评审会议，由研发/量化/运维三方确认文档准确。

### 步骤 8.2：前端与产品协同
- **目标**：使前端界面展示训练任务、模型版本、部署状态。
- **任务**：
  1. 生成 OpenAPI Schema（`uvicorn src.strategy.app:app --reload`，访问 `/docs` 导出）；
  2. 提供样例 JSON：训练提交请求、模型列表响应、部署结果事件；
  3. 协助前端联调接口，确保部署按钮触发后能看到实时进度（利用 Redis 订阅或 REST 轮询）。
- **验证**：前端演示流程：提交训练→查看任务进度→激活→部署→查看策略状态。

---

## 阶段 9：验收与上线标准

在全部开发完成后，按以下清单进行验收：

1. **单元测试**：运行 `pytest tests/ai_predicting_model tests/optimizer_service tests/strategy -k "trend"`，通过率 100%。
2. **集成测试**：
   - 使用 `scripts/train_trend_model.py` 在测试数据上训练一次，确认模型成功注册；
   - 通过 API 激活并部署模型，使用 `StrategyRunner` 或仿真环境跑一段历史数据，输出交易绩效报告。
3. **性能验证**：
   - 训练阶段 GPU 利用率与耗时符合预期；
   - 策略推理延迟 < 100ms，未出现事件丢失。
4. **监控与告警**：Prometheus 指标在 Grafana 面板可见；日志进入集中平台；训练失败触发告警。
5. **运维准备**：
   - CI/CD pipeline 增加训练任务构建、模型制品上传流程；
   - 发布手册包含回滚步骤、模型文件备份策略。
6. **文档审查**：确认本文档及新增文档在代码库中更新至最新状态。

完成以上验收，即可进入生产部署阶段，确保趋势概率预测策略系统稳定上线。
