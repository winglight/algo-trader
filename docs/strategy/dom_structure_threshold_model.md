# DOM 自适应阈值模型接入说明

本文档介绍 `DomStructureStrategy` 新增的外部阈值模型依赖，帮助部署团队快速实现集成。

## ThresholdModelClient 协议

策略通过 `src/strategies/adaptive_threshold.py` 中定义的 `ThresholdModelClient` 协议请求模型建议：

```python
class ThresholdModelClient(Protocol):
    def predict_thresholds(self, features: Mapping[str, float]) -> Mapping[str, float]:
        ...
```

实现方需同步返回一个包含阈值建议的 `Mapping`，键名与策略内部使用的阈值一致，例如：

- `volatility_scale`
- `ofi_threshold`
- `obi_long_threshold`
- `obi_short_threshold`
- `stacking_intensity_buy` / `stacking_intensity_sell`

返回值将以优先级方式覆盖自适应阈值（即模型>人工 override>自适应），同时保留在 `metadata["model_thresholds"]` 中，便于审计。

## 请求特征

策略在每次 DOM 快照上报时构造特征字典，包含但不限于：

- 波动率量化：`volatility_scale`、`realised_volatility`、`volatility_scale_last`
- 市场状态：`regime_*`、`zone_*` one-hot 特征、`trend_score`、`momentum`
- DOM 统计：`metric_ofi`、`metric_obi`、`metric_stacking_intensity_buy/sell`、`metric_fake_breakout_prob`
- 归一化指标：`normalized_imbalance`、`total_depth`、`spread`
- 自适应阈值快照：`adaptive_<name>_smoothed/raw/quantile`

所有数值均为 `float`，调用方无需处理缺失字段。

## 策略参数

新增参数用于控制模型调用：

| 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `threshold_model_enabled` | 是否启用外部阈值模型 | `false` |
| `threshold_model_refresh_seconds` | 模型结果刷新间隔（秒） | `1.0` |

策略还公开只读的 `threshold_model_timeout_seconds` 属性（默认 0.25 秒）控制单次调用超时，必要时可在部署时通过继承策略覆盖。

## 失败降级

- 超时 (`threshold_model_timeout_seconds`) 或异常会被捕获并记录遥测事件 `Threshold model timeout/error`。
- 当模型不可用时，策略回退到纯自适应逻辑，继续生成信号。
- 上一次成功的模型结果仅在刷新周期内复用；失败时不会沿用陈旧值。

## 遥测与信号元数据

生成信号时会附加以下字段：

- `metadata["model_thresholds"]`: 最新模型阈值（若存在）
- `metadata["adaptive_thresholds"]`: 自适应阈值详情（含 `model_applied` 标记）

## 示例配置

可参考 `config/strategies/dom_structure_threshold_model.example.yml`：

```yaml
strategy:
  name: dom-structure-es
  symbol: ES
  params:
    threshold_model_enabled: true
    threshold_model_refresh_seconds: 0.5
  dependencies:
    threshold_model_client:
      class: algo_gateway.clients.thresholds.HttpThresholdModelClient
      options:
        endpoint: http://threshold-model:8080/api/v1/dom
        auth_token: ${DOM_THRESHOLD_MODEL_TOKEN}
```

> `threshold_model_client` 的构造由部署层负责，可通过依赖注入容器或工厂方法实例化。

集成完成后，可在日志中搜索 `model_thresholds` 字段或遥测事件验证模型生效情况。
