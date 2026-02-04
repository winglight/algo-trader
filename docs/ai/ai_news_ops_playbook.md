# AI/News Ops 全流程 Playbook

本 Playbook 说明 AI/News 服务的 **数据准备 → 训练 → 验证 → 上线 → 监控** 全流程。所有步骤均围绕 **AI Model Ops 服务（8106）** 与 **News 服务（8107）**，并保持与主程序、策略服务解耦。

---

## 1. 服务启动与入口

### 1.1 启动 AI/News/前端/MLflow

建议的本地启动顺序：

```bash
./scripts/run/backend.sh ai_model_ops
./scripts/run/backend.sh news
./scripts/run/frontend_model_ops.sh dev
mlflow ui --port 5000 --backend-store-uri sqlite:///mlflow/mlflow.db --default-artifact-root ./mlflow/artifacts
```

### 1.2 Swagger / OpenAPI

- AI Model Ops：`http://localhost:8106/docs` 或 `http://localhost:8106/swagger`
- News Service：`http://localhost:8107/docs` 或 `http://localhost:8107/swagger`

---

## 2. 数据准备（不再缓存）

### 2.1 数据来源

- **数据直接读取 `data/market-data`**（不再生成 cache split）。
- 新建数据集的作用是 **登记数据集定义**（symbol / interval / split / start / end）。
- 数据集定义存储于：`data/ai_model_ops/datasets.json`

### 2.2 在前端注册数据集

进入 **Trend → Datasets** 页面：

1. 选择 `Symbol / Interval / Split / Start / End`
2. 点击“注册数据集”
3. 后端生成 dataset definition（不做数据缓存）

> 时间处理：前端输入日期按 **纽约时间** 解析，后端保存为 UTC。

### 2.3 在 API 注册数据集

`POST /ai-model-ops/datasets/splits`

```json
{
  "symbol": "MNQ",
  "interval": "1m",
  "split": "train",
  "start_at": "2024-01-01T00:00:00",
  "end_at": "2024-03-31T23:59:59"
}
```

返回示例：

```json
{
  "id": "mnq__1m__train__1704067200-1711929599",
  "symbol": "MNQ",
  "interval": "1m",
  "split": "train",
  "startAt": "2024-01-01T05:00:00+00:00",
  "endAt": "2024-03-31T23:59:59+00:00",
  "createdAt": "2026-02-04T09:00:00+00:00",
  "updatedAt": "2026-02-04T09:00:00+00:00"
}
```

---

## 3. 训练与验证

### 3.1 前端 Job Wizard

进入 **Trend → Job Wizard**：

1. 选择 **训练 / 验证 / 测试** 数据集（dataset IDs）
2. 选择资源模板（Templates）
3. 提交训练任务

训练请求会携带：

- `train_dataset_id`
- `validation_dataset_id`
- `test_dataset_id`（可选）

### 3.2 CLI 训练

可以通过脚本提交（示例）：

```bash
python scripts/ai/train_trend_model.py train \
  --model tft \
  --symbol MNQ \
  --timeframe 1m \
  --use-ai-model-ops \
  --api-url http://localhost:8106/ai-model-ops/train_jobs
```

> 如果通过 API/CLI 提交时需要指定数据集 ID，可在请求体中显式填写 `train_dataset_id` / `validation_dataset_id` / `test_dataset_id`。

---

## 4. 训练阶段日志与结果

每个训练任务都会落地：

- `logs/ai_model_ops/<job_id>.jsonl`（阶段日志）
- `data/artifacts/<job_id>/stages/<stage>.json`（阶段结果）

**日志内容**
- `stage_start`
- `stage_complete`
- `stage_failed`
- `job_complete`

前端 **模型列表页** 会读取日志文件与 artifacts 目录，生成阶段统计与最后一次结果摘要。

---

## 5. 模型列表页（Model Ledger）

位置：**Trend → Model Ledger**

功能：

1. 阶段运行统计：数据/训练/评估阶段的运行次数、成功/失败、最近时间
2. 阶段结果与日志：展示最新阶段结果摘要、日志路径
3. 指标横评：汇总训练 metrics 横向比较
4. 线上状态：调用次数、成功/失败、PnL、胜率

### 线上状态来源

- 来自 **策略服务**：`GET /strategies/models/telemetry`
- 数据源：`strategy_feedback` 表（调用次数、盈亏、收益率）
- 前端通过 `VITE_STRATEGY_API_BASE_URL` 直接访问策略服务

> 若策略服务未配置或不可达，页面显示“未接入策略服务”。

---

## 6. 模型上线

模型上线仍通过 **Trend → Models** 页面完成：

- 激活指定版本
- 发布 `activate` 事件
- 注册为当前 active model

上线后的运行情况由“模型列表页”展示线上状态统计。

---

## 7. MLflow 作用

MLflow 用于查看训练过程中的 **实验追踪与参数/指标记录**：

```bash
mlflow ui --port 5000 --backend-store-uri sqlite:///mlflow/mlflow.db --default-artifact-root ./mlflow/artifacts
```

访问：`http://localhost:5000`

> MLflow 记录与阶段日志 **互补**：
> - MLflow 关注实验可复现性与指标对比
> - 阶段日志与 artifacts 关注运行过程与输出文件

---

## 8. AI / News 服务独立性

- **AI Model Ops** 只负责训练、评估、上线
- **News 服务** 只负责新闻信号与模型训练
- **策略服务** 仅提供线上状态统计，不被 AI/News 直接依赖

---

## 9. 常见问题

### 9.1 为什么不再缓存？

- 直接读取 `data/market-data` 可避免重复存储
- 数据集定义只负责记录区间和 split，方便统一管理
- 训练阶段按 dataset IDs 直接拉取数据并分割

### 9.2 为什么必须有 train / validation？

训练流程要求至少具备：
- `train_dataset_id`
- `validation_dataset_id`

否则训练将报错。

---

## 10. 快速检查清单

- [ ] AI/News 服务运行（8106/8107）
- [ ] 前端 Model Ops 运行（5174）
- [ ] 数据集已注册（train/validation/test）
- [ ] 训练任务可通过 Job Wizard 提交
- [ ] `logs/ai_model_ops` 与 `data/artifacts` 生成阶段记录
- [ ] Model Ledger 页面能展示指标和阶段结果
- [ ] 策略服务可选配置，线上状态显示正常

