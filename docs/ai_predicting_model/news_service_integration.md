# 新闻情绪服务与 AI Model Ops 接口说明

> 本文描述新闻情绪服务在阶段 6.2 中与 AI Model Ops 的对接规范，包括模型注册接口、事件桥接及前端默认值刷新逻辑。

## 模型注册流程

1. 新闻服务完成训练后，调用 `POST /ai-model-ops/news-models/register` 注册子模型：

   ```json
   {
     "version": "news-v1",
     "metrics": { "accuracy": 0.92, "f1": 0.89 },
     "artifact_path": "data/models/news/news-v1",
     "metadata": {
       "embedding_dimension": 128,
       "score_min": 0,
       "score_max": 1,
       "latency_ms": 180,
       "description": "English headline sentiment baseline"
     }
   }
   ```

2. AI Model Ops 根据配置模板生成展示标签，并写入 `news_model_catalog`（当前以内存实现，后续可接入数据库）。
3. 若为首个注册版本，会被标记为默认激活版本，工作台训练表单会自动勾选该子模型。

### 元数据字段

| 字段 | 含义 |
| --- | --- |
| `embedding_dimension` | 词向量/特征维度，用于评估融合特征长度 |
| `score_min`、`score_max` | 情绪得分取值范围，前端用于显示及校验 |
| `latency_ms` | 推理时延，用于融合策略评估（缺省时使用 `news_integration.default_latency_ms`） |
| `description` | 选填，说明版本特性 |

## 事件桥接

- 新闻服务在模型激活时向 `news_service.model.activated` 发布事件，payload 至少包含 `{ "version": "news-vX" }`。
- AI Model Ops 的 `NewsActivationBridge` 监听该通道，并将 catalog 中的活跃版本更新为最新值。
- 当前实现提供 `POST /ai-model-ops/news-models/{version}/activate` 作为 HTTP 兼容入口，便于本地或 CI 环境直接触发。

## 工作台默认值更新

- 创建训练任务时，如果勾选“启用新闻特征”但未显式指定版本，API 会自动注入 catalog 中的活跃版本。
- 若没有可用的活跃版本，API 返回 `400`，提示先完成新闻模型注册。
- 优化任务沿用相同校验逻辑，但不会自动填充默认值，需显式选择版本。

## 配置项

`config/ai_model_ops.yml` 中新增 `news_integration` 段：

```yaml
news_integration:
  activation_channel: news_service.model.activated
  default_latency_ms: 250
  label_template: "{version} · range={score_min}-{score_max} · dim={embedding_dimension}"
```

- `activation_channel`：事件桥接监听的频道名称。
- `default_latency_ms`：注册 payload 未提供 `latency_ms` 时的默认值。
- `label_template`：前端展示标签模版，可按需调整。

## 回归测试

- `tests/ai_model_ops/test_api.py`：覆盖注册、列表查询、默认版本注入及异常分支。
- `tests/integration/test_news_model_registration.py`：模拟事件桥接更新活跃版本。
- `tests/scripts/test_train_news_model_cli.py`：验证训练 CLI 提交的注册 payload。

> 以上流程确保新闻子模型可以在两套服务之间同步，实现训练完成→注册→激活→工作台默认值更新的闭环。
