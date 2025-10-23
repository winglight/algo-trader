# AI Model Ops 部署与运维指引

本指引覆盖预测模型工作台与调度服务的本地演练、CI/CD 集成以及监控指标采集方案，配合阶段 4.2 的交付内容。

## 组件拓扑

AI Model Ops 服务由以下组件组成：

| 组件 | 说明 |
| --- | --- |
| `api` | FastAPI 应用，暴露 `/ai-model-ops` REST 接口与 `/ai-model-ops/metrics` 指标端点 |
| `worker` | Celery worker，消费 `train`、`optimize` 队列执行训练与超参任务 |
| `redis` | 队列与事件推送后端，默认映射到 `redis://redis:6379/0` |
| `mlflow` | 模型与实验追踪占位服务，默认监听 `http://localhost:5000` |

所有容器共享宿主机目录 `./artifacts`、`./logs`，用于存储训练产物与运行日志。

## 快速演练

1. 确保仓库根目录存在 `.env` 或环境变量 `AI_MODEL_OPS_CONFIG=config/ai_model_ops.yml`（`docker/docker-compose.ai-model-ops.yml` 会自动覆盖为 `config/ai_model_ops.compose.yml`）。
2. 在仓库根目录执行：

   ```bash
   docker compose -f docker/docker-compose.ai-model-ops.yml up --build
   ```

3. 通过 `http://localhost:8000/docs` 提交 `POST /ai-model-ops/train_jobs` 任务，或在前端工作台创建训练任务。
4. 在另一终端观察 `worker` 日志，确认阶段事件、检查点及模型注册记录。
5. 访问 `http://localhost:8000/ai-model-ops/metrics` 或配置 Prometheus 抓取以下指标：
   - `ai_model_ops_job_duration_seconds`：训练 / 超参任务耗时直方图；
   - `ai_model_ops_job_failures_total`：任务失败次数；
   - `ai_model_ops_gpu_utilisation_ratio`：按 GPU 设备统计的显存利用率（无 GPU 时为 `0`）。

## CI/CD 建议

CI/CD 流水线建议包含以下阶段：

1. **构建镜像**：
   - `docker build -f docker/Dockerfile.base -t algo-trader/base:latest .`
   - `docker build -f docker/Dockerfile.ai-model-ops -t algo-trader/ai-model-ops:${GIT_SHA} .`
2. **单元测试**：执行 `pytest tests/ai_model_ops` 以及 `pytest tests/ai_predicting_model -m "not news"`。
3. **端到端演练**（可选）：通过 `docker compose -f docker/docker-compose.ai-model-ops.yml up -d` 启动集群，运行 `scripts/train_trend_model.py` 提交演示任务并校验模型产物。
4. **制品发布**：将镜像推送至镜像仓库，生成包含配置、指标抓取说明的发布记录。

## 监控与告警

将 `/ai-model-ops/metrics` 接入 Prometheus 后，可以定义如下告警规则：

- 训练或优化任务失败率在 15 分钟内超过 5 次；
- 某 GPU 设备 `ai_model_ops_gpu_utilisation_ratio` 连续 10 分钟维持在 `>0.95`，提示扩容；
- 任务耗时直方图 P95 (`ai_model_ops_job_duration_seconds_bucket`) 超过预设阈值。

结合现有日志系统，可按 `job_id` 聚合日志，配合事件通道追踪训练阶段。部署文档建议与运维 Runbook 绑定，以支持快速回滚和灾备演练。

