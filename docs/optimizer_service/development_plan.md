# Optimizer 服务性能改造开发计划

## 开发进度跟踪表

| 阶段 | 任务范围 | 负责人 | 当前状态 | 备注 / 最新进展 |
| --- | --- | --- | --- | --- |
| A | 回测引擎批处理与内存控制 | 待分配 | 未开始 | 等待批次拆分实现与 Top-N 汇总改造 |
| B | 执行后端抽象与并发调度 | 待分配 | 未开始 | 需确认使用的执行框架（Dask / Ray / 线程池） |
| C | 服务层任务分片与结果存储重构 | 待分配 | 未开始 | 计划完善 Parquet 流式写入与元数据瘦身 |
| D | 配置扩展、API 输出调整与 GPU 预留 | 待分配 | 未开始 | 新增配置项及 GPU fallback 逻辑 |
| E | 端到端验证、性能基准与部署指南 | 待分配 | 未开始 | 集成测试、性能对比与运维文档编写 |

## 1. 文档与目标概述
- **需求来源**：《优化Optimizer任务的计算与存储方案.docx》提出的核心目标是通过“以时间换空间”的方式解决当前优化任务的内存爆炸、数据库写入失败与串行执行瓶颈，确保在 16GB/32GB RAM 的机器上稳定处理 1000+ 参数组合和月度级别行情数据。
- **总体方向**：
  1. 拆分参数组合，控制单批矢量化计算的峰值内存，并在批次层面逐步释放资源。
  2. 为批次执行引入并发/分布式调度抽象（优先 Dask/Ray，保留串行回退），充分利用多核或多节点资源。
  3. 调整结果存储策略，仅保留 Top-N 概要到数据库，将全量组合指标流式写入 Parquet，避免数据库单记录过大。
  4. 补充可配置项与 GPU 预留能力，使方案在不同硬件资源下可调优。

## 2. 现状梳理与约束
- **代码基线**：`src/optimizer_service/backtest.py` 的 `GridSearchBacktestEngine.evaluate` 目前一次性加载全部组合并在内存中完成 `_vectorized_simulation`，导致内存峰值与组合数线性增长。
- **服务层行为**：`src/optimizer_service/service.py` 在 `_accumulate_chunk_result` 中收集全部组合详情至 `_chunks`，进一步放大内存与数据库写入压力。
- **存储现状**：`combinations_store` 已具备将组合信息写入 Parquet 的基础能力，但未充分用于卸载数据库压力。
- **并行能力**：当前执行逻辑串行运行任务；框架层缺少分布式执行抽象，难以利用多核/多机。
- **资源限制**：目标机器 16GB/32GB 内存，需要严格控制单批内存与并发度，并通过配置适配环境。

## 3. 开发阶段划分
1. **阶段 A：回测引擎批处理与内存控制**
2. **阶段 B：执行后端抽象与并发调度**
3. **阶段 C：服务层任务分片与结果存储重构**
4. **阶段 D：配置扩展、API 输出调整与 GPU 预留**
5. **阶段 E：端到端验证、性能基准与部署指南**

以下章节分别描述每一阶段的任务拆分、代码改动、配置与测试要求。

---

## 4. 阶段 A：回测引擎批处理与内存控制
### 4.1 功能目标
- 支持根据行情长度与估算内存上限拆分参数组合批次。
- 保持现有向量化优势，在批次内复用同一价格数据，批次结束后主动释放中间结果。
- 在批次循环中维护滚动最佳结果和 Top-N 候选列表。

### 4.2 代码改动范围
| 模块 | 文件 | 类/方法 | 变更要点 |
| --- | --- | --- | --- |
| 回测引擎 | `src/optimizer_service/backtest.py` | `GridSearchBacktestEngine.evaluate` | 引入批次循环、估算批大小、流式写结果，维护全局 Top-N/最佳。|
| 回测引擎 | `src/optimizer_service/backtest.py` | `_vectorized_simulation` | 支持接受批次参数（索引范围或组合切片），避免一次性处理全量组合。|
| 回测引擎 | `src/optimizer_service/backtest.py` | 新增 `_estimate_batch_size`, `_iter_batches`, `_reduce_batch_results` 等辅助函数 | 实现批次大小估算（基于配置与行情数据长度）和批结果归并。|
| Sink | `src/optimizer_service/sinks.py`（若存在） | `CombinationStreamingSink.emit` | 确保支持批次级写入与在批次完成后释放缓存。|

### 4.3 实现步骤
1. **内存估算参数化**：
   - 在 `OptimizerServiceSettings`（`src/optimizer_service/config.py`）新增 `vector_batch_target_memory_mb`, `vector_batch_max_combinations`, `topk_summary_limit`。
   - 在 `GridSearchBacktestEngine.evaluate` 开头根据配置与行情长度估算单批可容纳组合数：`min(vector_batch_max_combinations, target_memory_bytes / (len(prices) * bytes_per_value))`。
2. **批次生成与循环**：
   - 将原先对 `combinations` 的直接向量化调用替换为 `for chunk in _iter_batches(...)` 循环。
   - 每批生成输入参数切片（保留组合索引，便于后续服务层追踪）。
   - 对每批调用 `_vectorized_simulation(prices, chunk)`，并立刻将结果交由 `CombinationStreamingSink.emit` 写出。
3. **滚动结果维护**：
   - 在批循环中维护一个大小为 `topk_summary_limit` 的最小堆或排序结构，更新 Top-N 组合与全局最佳指标。
   - 在批次完成后，将 Top-N 与最佳写入最终 `BacktestSummary`（`summary["rankings"]`, `summary["best_combination"]` 等）。
4. **资源释放**：
   - 确保批次结果使用完即删除引用（例如 `del batch_result`），或利用生成器避免累积。
   - 对 `_vectorized_simulation` 内部可能缓存的临时数组进行显式 `del` 或在函数内局部作用域结束后释放。
5. **兼容性处理**：
   - 若配置关闭批处理（`vector_batch_max_combinations` 为 None），保留现有一次性执行路径作为 fallback。

### 4.4 测试计划
- **单元测试新增**：
  - `tests/optimizer_service/test_backtest_engine.py::test_engine_batches_large_combinations`
    - 构造行情长度与组合数使批处理生效，断言批次数、Top-N 与最佳组合与原始逻辑一致。
  - `tests/optimizer_service/test_backtest_engine.py::test_engine_respects_topk_limit`
    - 验证仅保留配置规定的 Top-N 数据。
- **回归测试**：运行 `pytest tests/optimizer_service/test_backtest_engine.py`，确保批处理逻辑不破坏既有功能。
- **性能基线（阶段 E 中复用）**：记录批处理前后的内存峰值（可使用 `psutil` 或 Python `tracemalloc`）作为对比。

---

## 5. 阶段 B：执行后端抽象与并发调度
### 5.1 功能目标
- 引入可插拔的执行后端抽象，支持串行、线程/进程池、Dask/Ray 等不同实现。
- 在引擎层统一通过执行后端提交批任务，实现本地并行或分布式执行。
- 允许共享行情数据（通过广播或对象存储）降低重复加载成本。

### 5.2 代码改动范围
| 模块 | 文件 | 类/方法 | 变更要点 |
| --- | --- | --- | --- |
| 执行抽象 | 新增 `src/optimizer_service/execution.py` | `BacktestExecutionBackend`（协议/抽象基类） | 定义 `submit(batch_args) -> Future`、`as_completed(futures)`、`close()` 等接口。|
| 执行抽象 | 同文件 | `SynchronousExecutionBackend`, `ThreadPoolExecutionBackend`, `DaskExecutionBackend` | 提供至少串行实现；扩展至线程池（可选）；Dask 实现负责初始化 Client、广播价格数据、提交任务。|
| 配置 | `src/optimizer_service/config.py` | `OptimizerServiceSettings` | 新增执行后端相关配置：`execution_backend`, `execution_max_workers`, `execution_scheduler`, `execution_options`. |
| 回测引擎 | `src/optimizer_service/backtest.py` | `GridSearchBacktestEngine.__init__` / `evaluate` | 注入执行后端实例；批次循环改为向后端提交任务并拉取结果。|
| 服务装配 | `src/optimizer_service/service.py` / `worker.py` / `application.py` | 构建引擎时根据配置实例化后端，并在任务生命周期内管理其关闭。|

### 5.3 实现步骤
1. **执行协议定义**：
   - 在 `execution.py` 定义 `BacktestExecutionBackend` 协议，包含 `submit(callable, *args, **kwargs)`、`as_completed(futures)`、`close()` 方法。
2. **串行后端**：
   - 实现 `SynchronousExecutionBackend`，直接调用函数并返回伪 Future（例如 `SimpleNamespace(result=..., done=True)`）。供无依赖环境使用。 
3. **线程/进程池（可选）**：
   - 使用 `concurrent.futures` 实现本地并行版本，受 `execution_max_workers` 控制。确保批次参数与行情数组可被 picklable。 
4. **Dask 后端**：
   - 条件导入 `dask.distributed`；若不可用则抛出清晰错误或回退串行。
   - 在 `__enter__/__exit__` 或 `close()` 中管理 `Client` 生命周期。
   - 在 `submit` 时确保行情数据通过 `client.scatter` 或共享对象传递，避免重复拷贝。
5. **引擎集成**：
   - `GridSearchBacktestEngine.evaluate` 先根据配置决定使用的后端。
   - 对每个批次调用 `executor.submit(_vectorized_simulation, prices, chunk)` 并收集 Future。
   - 按 `as_completed` 顺序获取结果，更新 Top-N/最佳并触发 sink 写入。
6. **错误与回退**：
   - 捕获后端初始化失败（例如缺少 Dask），日志提示并自动使用 `SynchronousExecutionBackend`（除非配置强制失败）。
   - 确保 `close()` 在任务结束后执行，避免资源泄漏。

### 5.4 测试计划
- **单元测试新增**：
  - `tests/optimizer_service/test_execution.py::test_synchronous_backend_behaviour`
  - `tests/optimizer_service/test_execution.py::test_threadpool_backend_parallelism`
  - `tests/optimizer_service/test_execution.py::test_dask_backend_scatter_and_submit`（使用 `pytest.importorskip("dask.distributed")` 并基于本地 Scheduler 测试）。
  - `tests/optimizer_service/test_backtest_engine.py::test_engine_uses_executor`
    - 使用假 `FakeBackend` 捕获批次提交参数，验证引擎正确调度。
- **回归**：`pytest tests/optimizer_service/test_execution.py tests/optimizer_service/test_backtest_engine.py`
- **并发压力（阶段 E）**：在多核环境运行包含 1000+ 组合的大任务，观测 CPU/内存利用率和吞吐提升。

---

## 6. 阶段 C：服务层任务分片与结果存储重构
### 6.1 功能目标
- 将上层任务切分为与批处理相匹配的 chunk，并跟踪其状态、Top-N 摘要与外部存储指针。
- 确保服务层 `_chunks` 结构不再累积全量组合详情，只保留必要摘要。
- 支持在任务完成时将多个 Parquet 临时文件合并并产出最终 URI，供 API 查询使用。

### 6.2 代码改动范围
| 模块 | 文件 | 类/方法 | 变更要点 |
| --- | --- | --- | --- |
| 服务调度 | `src/optimizer_service/service.py` | `_enqueue_chunk_tasks` | 根据批处理配置生成 chunk，并附带组合索引范围 / 行情分片信息。|
| 服务调度 | 同文件 | `_accumulate_chunk_result`, `_summarize_chunk_results` | 仅缓存 Top-N 数据与组合存储 URI，清除原有大列表缓存逻辑。|
| 存储 | `src/optimizer_service/combinations_store.py` | `write_task_combinations`, `merge_task_combination_chunks` | 支持批次写入 Parquet、合并临时文件、返回 URI；附加 Top-N 摘要写入元数据。|
| 计划存储 | `src/optimizer_service/plan_store.py` | 相关方法 | 调整 `_chunks` 结构以适应新摘要字段；确保数据库存储字段不会爆炸。|
| API | `src/optimizer_service/routes/*.py`（如有） | 任务查询接口 | 返回 Top-N 摘要与 `combinations_uri`，移除冗余字段。|

### 6.3 实现步骤
1. **Chunk 参数扩展**：
   - `_enqueue_chunk_tasks` 在创建任务消息时包含 `combination_start`, `combination_end`, `chunk_id` 等元数据。
   - 若使用分布式执行，确保这些信息在 worker 侧可用于匹配批次结果与全局索引。
2. **结果积累重构**：
   - `_accumulate_chunk_result` 改为：
     - 将 `result.top_combinations`（限定 Top-N）加入 `_chunks["staging"]["top_combinations"]`。
     - 记录 `result.combinations_uri` 或临时 Parquet 文件路径。
     - 更新 chunk 状态（完成/失败）与统计数据（耗时、组合数）。
   - 移除原先对 `result.combinations` 的直接复制。
3. **Parquet 写入流程**：
   - `CombinationStreamingSink` 在批次结束时调用 `combinations_store.write_task_combinations(task_id, chunk_id, records)`，写入单独 Parquet 文件。
   - `_summarize_chunk_results` 在任务全部完成后调用 `merge_task_combination_chunks`，将临时文件合并为 `final_uri` 并清理临时数据。
   - 将 `final_uri` 存入任务结果，供查询使用。
4. **Top-N 汇总**：
   - 在任务完成时按得分排序合并各 chunk Top-N，生成全局 Top-N 和最佳组合指标。
   - 更新计划与任务记录结构，使数据库仅保存 Top-N 数据、最终 URI 及统计摘要（组合总数、耗时、失败 chunk 等）。
5. **兼容性与迁移**：
   - 若历史任务仍使用旧字段（`metrics["combinations"]`），需要在 API 层进行兼容处理：若新字段缺失则回退到旧结构。
   - 在部署前清理数据库 schema（如必要），确保字段长度限制满足新摘要数据。

### 6.4 测试计划
- **单元/集成测试新增**：
  - `tests/optimizer_service/test_service.py::test_chunk_results_store_only_topn`
    - 模拟多个 chunk 返回，断言 `_chunks["staging"]` 仅保留 Top-N 摘要与 URI。
  - `tests/optimizer_service/test_service.py::test_chunks_merge_parquet`
    - 利用临时目录检查 Parquet 文件合并逻辑。
  - `tests/optimizer_service/test_combinations_store.py::test_write_and_merge`
    - 针对新写入/合并 API 的细化测试。
  - `tests/optimizer_service/test_api.py::test_task_response_contains_uri`
    - 验证 API 响应结构更新。
- **回归**：`pytest tests/optimizer_service/test_service.py tests/optimizer_service/test_combinations_store.py`
- **存储压力测试（阶段 E）**：模拟 1000+ 组合数据，确认数据库写入成功，Parquet 文件大小在可控范围内。

---

## 7. 阶段 D：配置扩展、API 输出调整与 GPU 预留
### 7.1 功能目标
- 将批处理、执行后端、Top-N 限制等参数通过配置文件/环境变量暴露，方便根据硬件调整。
- 更新 CLI/API 文档，确保外部依赖方了解新字段与可配置项。
- 为 GPU 计算预留开关和代码路径，确保在缺少 GPU 库时安全回退。

### 7.2 代码改动范围
| 模块 | 文件 | 类/方法 | 变更要点 |
| --- | --- | --- | --- |
| 配置 | `src/optimizer_service/config.py` | `OptimizerServiceSettings` | 新增字段并提供默认值、环境变量映射。|
| CLI/应用 | `src/optimizer_service/application.py`、`src/optimizer_service/cli.py` | 初始化配置 | 支持加载新配置项，输出诊断信息（例如当前后端类型、批大小估算）。|
| API 文档 | `docs/optimizer_service/` | 更新/新增文档 | 记录新配置项、响应格式与部署建议。|
| 回测引擎 | `src/optimizer_service/backtest.py` | GPU 模式切换逻辑 | 在 `_vectorized_simulation` 内判断 `enable_gpu`，尝试导入 CuPy/Numba，失败则回退并记录日志。|

### 7.3 实现步骤
1. **配置与默认值**：
   - 在 `OptimizerServiceSettings` 增加字段：
     - `vector_batch_target_memory_mb`（默认 1024）
     - `vector_batch_max_combinations`（默认 128）
     - `topk_summary_limit`（默认 50）
     - `execution_backend`（默认 `synchronous`）
     - `execution_max_workers`（默认 `min(cpu_count, 4)`）
     - `execution_scheduler`（Dask 使用，默认 `threads`）
     - `enable_gpu`（默认 False）
   - 支持从 `.env` 或环境变量中覆盖。
2. **配置文档与校验**：
   - 更新 `config` 或 `README` 中的说明，加入使用建议（例如在 16GB 机器上将批内组合数限制在 64）。
   - 在配置加载时校验值范围（非负、Top-N 不超过批大小等）。
3. **API/CLI 输出**：
   - 在任务创建或查询 API 中返回 `combinations_uri`, `top_combinations` 字段，并标注版本。
   - CLI/日志输出当前执行后端和批处理参数，便于调试。
4. **GPU 预留**：
   - 在 `_vectorized_simulation` 检查 `settings.enable_gpu`。
   - 尝试导入 `cupy`；若失败则记录警告并继续使用 NumPy。
   - 如果成功，提供 GPU 版本的核心运算（使用 CuPy 数组或 Numba JIT）。
   - 添加 `pytest.mark.skipif` 的测试覆盖 GPU 分支（在 CI 中跳过、在有 GPU 的环境运行）。

### 7.4 测试计划
- **单元测试新增**：
  - `tests/optimizer_service/test_config.py::test_settings_defaults_and_env_override`
  - `tests/optimizer_service/test_backtest_engine.py::test_gpu_flag_fallback`
    - 模拟 `enable_gpu=True` 且缺少 CuPy，确认回退逻辑。
- **文档验证**：确保 `docs/optimizer_service/README.md`（或新增 `deployment.md`）中描述与实现一致。
- **手动检查**：在本地设置不同环境变量运行 `python -m optimizer_service.cli plan`（如有），确认配置生效。

---

## 8. 阶段 E：端到端验证与部署
### 8.1 目标
- 验证优化任务在真实数据规模下的稳定性、性能与结果准确性。
- 确保新存储格式与旧数据兼容，提供必要的迁移与回滚策略。

### 8.2 执行步骤
1. **端到端测试**：
   - 在 staging 环境运行包含 ≥1151 组合、≥40 万行情点的任务。
   - 记录总耗时、内存峰值、Top-N 结果与历史单批结果一致性。
2. **性能对比**：
   - 与旧版本对比总耗时、内存峰值、数据库写入成功率。
   - 验证 Parquet 文件大小与读取性能（用 `pandas.read_parquet` 抽样）。
3. **容错测试**：
   - 模拟单个 chunk 失败（例如在执行后端抛异常），确认服务层能够标记失败并重试或终止任务。
   - 检查未完成任务的临时 Parquet 是否会清理。
4. **部署清单**：
   - 更新依赖（如 Dask/Ray），提供安装与配置说明。
   - 调整队列或 worker 并发配置，使单机同一时间仅运行有限并发优化任务。
   - 监控指标：内存使用、任务耗时、Parquet 写入失败率。
5. **回滚策略**：
   - 保留旧版本部署包与配置；若新方案出现严重问题，可立即切换。
   - 提供迁移脚本用于将新任务结果回写为旧字段格式（如临时需要）。

### 8.3 测试命令清单
- 自动化：
  - `pytest tests/optimizer_service/test_backtest_engine.py`
  - `pytest tests/optimizer_service/test_execution.py`
  - `pytest tests/optimizer_service/test_service.py`
  - `pytest tests/optimizer_service/test_combinations_store.py`
  - `pytest tests/optimizer_service/test_api.py`
  - （可选）`pytest -k gpu --maxfail=1 --disable-warnings`
- 手工：
  - 运行优化任务脚本（例如 `python scripts/run_optimizer_task.py --plan default`）。
  - 使用监控工具（`htop`, `dstat`）记录资源占用。
  - 抽样下载 `combinations_uri` 对应的 Parquet 验证数据质量。

---

## 9. 里程碑与交付物
| 阶段 | 预估工期 | 关键交付物 |
| --- | --- | --- |
| 阶段 A | 3-4 天 | 批处理能力、Top-N 聚合、对应单元测试 |
| 阶段 B | 4-5 天 | 执行后端抽象、Dask 后端实现、并行单元测试 |
| 阶段 C | 4-5 天 | 服务层分片改造、Parquet 存储、API 更新 |
| 阶段 D | 2-3 天 | 配置扩展、文档、GPU 预留与测试 |
| 阶段 E | 3 天 | 端到端性能验证、部署说明、回滚策略 |

总计约 16-20 个工作日，可根据团队规模并行推进（例如阶段 A 与 C 可部分交叉，阶段 B 需要等待阶段 A 的批次接口稳定后再开始）。

---

## 10. 风险与缓解措施
- **Dask/Ray 依赖与部署复杂度**：提前在 staging 环境验证依赖安装，必要时提供 Docker 镜像。若部署窗口紧张，先上线线程池版本，再逐步引入 Dask。
- **Parquet 文件一致性**：确保写入操作具备原子性（先写临时文件再 rename）。如任务失败需自动清理孤立文件。
- **旧任务兼容**：API 层应保持向后兼容，提供迁移脚本或条件判断。
- **GPU 库缺失**：默认关闭 GPU，启用时记录日志并在失败时回退，避免影响主流程。

---

## 11. 验收标准
1. 在 32GB RAM 的服务器上，使用月度级别行情数据（400 万点）和 ≥1000 组合运行优化任务，任务可在无 OOM、无数据库写入失败情况下完成。
2. 并行版本相较串行至少带来 2 倍吞吐提升（以相同资源配置下比较）。
3. 数据库记录体积降低至原先的 5% 以内，Top-N/摘要字段可直接用于前端展示。
4. 任务结果提供 Parquet URI，可成功读取并与实时计算结果对齐。
5. 自动化测试覆盖新核心逻辑，CI 持续通过。

---

## 12. 后续迭代建议
- **GPU 优化实验**：在阶段 D 完成后，可评估引入 CuPy/Numba 的收益，在大数据量场景下对比 CPU/GPU 性能。
- **自适应批次调度**：根据实时内存使用（通过 `psutil`）动态调整下一批大小，进一步提高资源利用率。
- **指标可视化**：基于 Parquet 结果构建分析工具，支持按参数或时间窗口筛选。
- **任务优先级与限流**：在任务队列层引入限流策略，避免同时运行过多大型优化任务。

