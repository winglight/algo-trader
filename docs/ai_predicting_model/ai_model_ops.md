# AI Model Ops 部署与运维指引

本指引覆盖预测模型工作台与调度服务的本地演练、CI/CD 集成以及监控指标采集方案，配合阶段 4.2 的交付内容。

## 组件拓扑

AI Model Ops 服务由以下组件组成：

| 组件 | 说明 |
| --- | --- |
| `api` | FastAPI 应用，暴露 `/ai-model-ops` REST 接口与 `/ai-model-ops/metrics` 指标端点 |
| `worker-train` | Celery worker，消费 `train` 队列执行训练与回测任务 |
| `worker-optimize` | Celery worker，消费 `optimize` 队列执行超参搜索（限流至同机单任务） |
| `redis` | 队列与事件推送后端，默认映射到 `redis://redis:6379/0` |
| `mlflow` | 模型与实验追踪占位服务，默认监听 `http://localhost:5000` |
| `dask`（可选） | 分布式执行后端，提供批量训练 / 优化调度能力 |
| `ray`（可选） | Ray Tune 扩展依赖，后续用于强化优化任务并发 |

所有容器共享宿主机目录 `./artifacts`、`./logs`，用于存储训练产物与运行日志。

## 快速演练

1. 确保仓库根目录存在 `.env` 或环境变量 `AI_MODEL_OPS_CONFIG=config/ai_model_ops.yml`（`docker/docker-compose.ai-model-ops.yml` 会自动覆盖为 `config/ai_model_ops.compose.yml`）。
2. 在仓库根目录执行：

   ```bash
   docker compose -f docker/docker-compose.ai-model-ops.yml up --build
   ```

3. 通过 `http://localhost:8000/docs` 提交 `POST /ai-model-ops/train_jobs` 任务，或在前端工作台创建训练任务。
4. 在另一终端观察 `worker-train` / `worker-optimize` 日志，确认阶段事件、检查点及模型注册记录。
5. 访问 `http://localhost:8000/ai-model-ops/metrics` 或配置 Prometheus 抓取以下指标：
   - `ai_model_ops_job_duration_seconds`：训练 / 超参任务耗时直方图；
   - `ai_model_ops_job_failures_total`：任务失败次数；
   - `ai_model_ops_gpu_utilisation_ratio`：按 GPU 设备统计的显存利用率（无 GPU 时为 `0`）。

## 依赖安装与配置

| 依赖 | 安装命令 | 说明 |
| --- | --- | --- |
| 基础运行环境 | `pip install -r requirements.txt` | 包含 FastAPI、Celery、Redis 客户端等核心依赖。 |
| Dask | `pip install "dask[distributed]==2024.8.0"` | 为超参搜索提供分布式执行后端。安装后可通过 `dask scheduler` / `dask worker` 在独立节点启动集群。 |
| Ray | `pip install "ray[default]==2.33.0"` | 计划用于 Ray Tune 优化任务。请在调度机设置 `RAY_DISABLE_DASHBOARD=1` 以降低内存占用。 |

推荐在调度主机或独立节点为 Dask、Ray 分别准备 systemd 单元或容器化编排，保证在 API 与 Worker 服务启动前就绪。示例命令如下：

```bash
# Dask 单机调度器 + Worker（2 进程，每进程 4 线程）
dask scheduler --host 0.0.0.0 --port 8786 &
dask worker tcp://scheduler:8786 --nprocs 2 --nthreads 4 --memory-limit 12GB &

# Ray head 节点
RAY_DISABLE_DASHBOARD=1 ray start --head --node-ip-address=0.0.0.0 --port=6379
```

将生成的调度地址注入 `optimizer_service` 环境变量（例如 `OPTIMIZER_EXECUTION_BACKEND=dask`、`OPTIMIZER_DASK_SCHEDULER=tcp://scheduler:8786`），并通过 Helm values 或 Compose 文件透传给 AI Model Ops API。

## CI/CD 建议

CI/CD 流水线建议包含以下阶段：

1. **构建镜像**：
   - `docker build -f docker/Dockerfile.base -t algo-trader/base:latest .`
   - `docker build -f docker/Dockerfile.ai-model-ops -t algo-trader/ai-model-ops:${GIT_SHA} .`
2. **单元测试**：执行 `pytest tests/ai_model_ops` 以及 `pytest tests/ai_predicting_model -m "not news"`。
3. **端到端演练**（可选）：通过 `docker compose -f docker/docker-compose.ai-model-ops.yml up -d` 启动集群，运行 `scripts/ai/train_trend_model.py` 提交演示任务并校验模型产物。
4. **制品发布**：将镜像推送至镜像仓库，生成包含配置、指标抓取说明的发布记录。

## Worker 与队列并发策略

为避免训练与超参优化互相争抢资源，推荐拆分独立 Worker 并限定并发：

| 服务 | 消费队列 | 建议并发 | 适用场景 | Compose/K8s 启动命令 |
| --- | --- | --- | --- | --- |
| `worker-train` | `ai_model_ops.train` | 4（可按 CPU 核数调节） | 常规训练、回测任务 | `python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 4` |
| `worker-optimize` | `ai_model_ops.optimize` | 1 | 超参优化、AutoML 任务，限制同机仅运行一个作业 | `python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.optimize --concurrency 1` |

`scripts/ai/ai_model_ops_worker.py` 现支持 `--queues` 与 `--concurrency` 参数，可在裸机、Compose、Kubernetes 部署中灵活覆盖配置文件值。生产环境建议：

- 将 `worker-optimize` 调度到独立节点或为其容器配置更高内存 / GPU 配额；
- 若需横向扩容优化任务，可增加多台 `worker-optimize` 主机，每台仍保持 `--concurrency 1`，由调度器实现多机并行；
- 使用 Celery 的队列优先级或速率限制（`task_annotations`）配合监控阈值，实现自动降载。

## 监控与告警

将 `/ai-model-ops/metrics` 接入 Prometheus 后，可以定义如下告警规则：

- 训练或优化任务失败率在 15 分钟内超过 5 次；
- 某 GPU 设备 `ai_model_ops_gpu_utilisation_ratio` 连续 10 分钟维持在 `>0.95`，提示扩容；
- 任务耗时直方图 P95 (`ai_model_ops_job_duration_seconds_bucket`) 超过预设阈值。

此外需要重点监控下列指标及报警阈值：

| 指标 | Prometheus 名称 | 告警阈值 | 备注 |
| --- | --- | --- | --- |
| Worker 内存使用率 | `process_resident_memory_bytes{service="ai-model-ops"}` | 超过宿主机可分配内存的 85%，持续 5 分钟 | 结合 Node Exporter 的宿主机指标，防止 worker OOM。 |
| 任务耗时 P95 | `histogram_quantile(0.95, sum by (le, job_type)(rate(ai_model_ops_job_duration_seconds_bucket[5m])))` | 训练任务 > 45 分钟；优化任务 > 90 分钟 | 通过 `job_type` 标签拆分训练与优化任务。 |
| Parquet 写入失败率 | `rate(ai_model_ops_parquet_write_failures_total[5m]) / rate(ai_model_ops_parquet_write_attempts_total[5m])` | 连续 10 分钟高于 2% | 需配合日志定位对象存储 / 文件系统异常。 |

其中 `ai_model_ops_parquet_write_failures_total` 与 `ai_model_ops_parquet_write_attempts_total` 建议由写入 DOM/优化产物的服务在失败与尝试时分别自增，以区分业务错误与存储故障。

结合现有日志系统，可按 `job_id` 聚合日志，配合事件通道追踪训练阶段。部署文档建议与运维 Runbook 绑定，以支持快速回滚和灾备演练。

