# 阶段 E 多核压力测试方案

本说明旨在帮助团队在阶段 E 性能复测前完成“1000+ 参数组合”场景下的吞吐量与资源占用量验证，确保执行后端（同步、线程池、Dask 等）在多核环境中表现稳定并具备可量化的收益指标。

## 基线准备

1. **环境**：
   - Python 3.11（与生产一致），确保 `requirements.txt` 已安装。
   - 建议使用 8 核及以上的物理或虚拟机，允许通过 `taskset`/`numactl` 控制 CPU 亲和性。
   - 若需对比 Dask，请额外安装 `dask[distributed]`，并确认可以在本地启动 scheduler + worker。
2. **数据与配置**：
   - 使用 `tests/optimizer_service` 提供的合成数据或通过 `scripts/env/generate_market_data_env.py` 拉取真实行情快照。
   - 调整 `OptimizerServiceSettings` 中的 `vector_batch_max_combinations`、`execution_backend`、`execution_max_workers` 等关键参数，以覆盖同步 / 线程 / Dask 三种模式。

## 建议压测脚本

`scripts/run_optimizer_benchmark.py` 已包含参数空间生成、作业提交与运行统计逻辑。为阶段 E，可在此基础上添加或覆盖如下配置：

```bash
python scripts/run_optimizer_benchmark.py \
  --scenario large-grid \
  --backend thread \
  --max-workers 16 \
  --combinations 1200 \
  --output bench-thread.json
```

> **说明**：脚本内部的 `ScenarioConfig` 支持自定义 `OptimizerParameterSpace`。将 `alpha`、`beta`、`gamma` 等维度扩展到 10×12×12 以上，即可快速构造 1000+ 组合的测试空间。可通过临时补丁或额外 YAML 文件传参，避免硬编码。

### 自定义场景建议

- 新增 `ScenarioConfig(name="multi-core-grid", ...)`，批量生成 1200~1500 组合；
- 针对线程池：`execution_backend="thread"`，`execution_max_workers` 取 CPU 核数、2×核数 两档；
- 针对 Dask：`execution_backend="dask"`，结合 `--scheduler tcp://127.0.0.1:8786` 与 `dask-worker --nprocs 4 --nthreads 2` 对比。

## 指标采集

1. **吞吐量**：`ScenarioResult.runtime_seconds` 搭配组合数得到 `combinations_per_second`；额外计算每批次平均耗时（可在脚本中记录 `backend.submit` 的批次大小与完成时间）。
2. **CPU / 内存**：
   - `run_optimizer_benchmark.py` 已启用 `tracemalloc` 统计峰值内存；
   - 建议结合 `psutil.Process().cpu_percent(interval)` 或 `pidstat -u 1 -p <pid>`，记录 CPU 利用率与上下波动；
   - 若测试 Dask，可在 scheduler UI 中截图 `Task Stream` 与 `CPU` 面板作为佐证。
3. **I/O 与系统资源**：通过 `iostat -xz 1`/`dstat --net --disk` 观察磁盘与网络瓶颈，特别是 Dask 广播共享数据时。

## 对比与复测步骤

1. **同步 vs. 线程池**：在相同组合数与批次配置下，测量吞吐提升幅度（例如 `thread` 模式比同步快 1.8×）。
2. **线程池 vs. Dask**：当组合数 ≥ 1500 且单次回测耗时较长时，验证 Dask 是否带来额外收益，并评估调度开销。
3. **回归基线**：选择最佳配置（通常是线程池 + 物理核数）作为阶段 E 复测基线，记录：
   - 平均吞吐量（组合/秒）、P95 批处理延迟；
   - 峰值内存、CPU 利用率；
   - 关键日志片段（`optimizer_service` 进度日志与执行后端告警）。

最后，将三种模式的测量结果整理为表格存档至 `docs/optimizer_service/`，并在阶段 E 复盘会议上复现测试流程，以确保优化路径可追溯。
