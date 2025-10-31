# DOM ML 阈值预测集成说明

## 1. 功能概览
- `AdaptiveThresholdState` 已经在策略内部维护波动率、分位数和滞后平滑结果，可直接作为 ML 特征输入或与模型输出融合。
- `DomStructureStrategy` 在初始化阶段构造并持有上述状态，同时缓存当前市场 regime、缩放因子等上下文信息，为后续的 ML 阈值融合提供落点。
- 遥测日志与信号元数据已经包含 `adaptive_thresholds`、`adaptive_debug` 等调试字段，可扩展用于记录模型阈值和最终融合结果。
- 运行时参数更新接口支持重置/覆盖自适应阈值，便于在模型故障时回滚或排障。

## 2. 集成步骤

### 2.1 定义 `ThresholdModelClient`
1. 在 `src/strategies/adaptive_threshold.py` 内声明 `ThresholdModelClient` 协议，约定 `predict_thresholds(features: Mapping[str, float]) -> Mapping[str, float]`。
2. 提供至少一个实现，例如基于 HTTP 的客户端：
   ```python
   @dataclass(slots=True)
   class HttpThresholdModelClient(ThresholdModelClient):
       endpoint: str
       timeout: float = 0.2

       async def predict_thresholds(self, features: Mapping[str, float]) -> Mapping[str, float]:
           async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
               async with session.post(self.endpoint, json={"features": features}) as resp:
                   resp.raise_for_status()
                   payload = await resp.json()
           return payload.get("thresholds", {})
   ```
3. 约定返回值 key 与策略内部阈值名称一致（例如 `stacking_intensity_threshold`, `ofi_threshold`, `obi_long_threshold`, `obi_short_threshold`, `volatility_scale`）。

### 2.2 在策略中注入模型客户端
1. 扩展 `DomStructureStrategy.set_dependencies`，新增可选参数 `threshold_model_client`，并在内部保存以便 `_on_dom_snapshot` 使用。
2. 为策略新增开关/节流参数（推荐）：
   - `enable_threshold_model: bool`
   - `threshold_model_refresh_seconds: float`
   - `threshold_model_timeout_seconds: float`
   - `threshold_model_weight: float`（0~1，控制模型与规则阈值的权重）
3. 在 `_on_dom_snapshot` 或 `_evaluate_conditions` 前构造特征字典，至少包含：
   - 波动率相关：`volatility`, `volatility_scale`（来自 `AdaptiveThresholdState`）。
   - 分位数相关：`ofi_quantile`, `stacking_quantile`, `obi_long_quantile`, `obi_short_quantile`。
   - 市场状态：`regime`, `trend_score`。
   - 当前静态阈值、手工覆盖值等（便于模型了解基线）。
4. 当满足刷新间隔时异步调用 `threshold_model_client.predict_thresholds(features)`，将结果写入缓存，超时或异常时记录 warning 并保持上次值或回退至自适应阈值。

### 2.3 阈值融合与降级
1. 设计融合逻辑：`final = weight * model_value + (1 - weight) * adaptive_value`，若模型未返回对应 key 则直接使用自适应值。
2. 对模型给出的 `volatility_scale` 先钳制到 `scale_bounds`，再进入现有的 `smooth()` 流程，确保滞后/平滑机制仍生效。
3. 失败降级策略：
   - 网络或序列化异常：记录遥测 + 回退自适应阈值；
   - 模型返回空字典：视为“保持上一帧模型输出”，若无历史值则回退；
   - 连续失败次数超过阈值时自动关闭 `enable_threshold_model` 并触发遥测告警。

## 3. 配置说明

### 3.1 策略参数
在参数定义与默认值（`parameter_definitions` / `default_parameters`）中加入以下字段，便于 API/UI 配置：

| 参数名 | 类型 | 建议默认值 | 说明 |
| --- | --- | --- | --- |
| `enable_threshold_model` | bool | `False` | 全局开关，关闭时完全跳过模型调用 |
| `threshold_model_refresh_seconds` | float | `1.0` | 同一模型输出的最小刷新间隔 |
| `threshold_model_timeout_seconds` | float | `0.2` | 单次 RPC 超时，超时后回退自适应逻辑 |
| `threshold_model_weight` | float | `0.5` | 融合权重，1 表示完全使用模型输出 |
| `threshold_model_feature_flags` | list[str] | `[]` | 可选，用于按需禁用部分特征 |

### 3.2 服务依赖注册
1. 在策略服务装配阶段，将模型客户端写入 `StrategyServiceResources.shared_dependencies`，这样 `StrategyManager.set_shared_dependencies` 会把它注入到所有策略实例中。
2. 若只对单一策略启用，可在注册策略后调用 `strategy.set_dependencies(threshold_model_client=client)` 进行定向注入。
3. 推荐在 `config/strategy_service.yml` 增设 `threshold_model` 区域，包含：
   ```yaml
   threshold_model:
     endpoint: http://ml-threshold-service:8080/predict
     timeout_seconds: 0.2
     refresh_seconds: 1.0
     weight: 0.5
   ```
   初始化资源时读取该段配置，实例化 `HttpThresholdModelClient`，并写入 `shared_dependencies["threshold_model_client"]`。

### 3.3 运行时调参
- 通过策略服务提供的参数更新接口（REST/CLI）动态启用或调整模型相关参数。
- 使用 `adaptive_threshold_override` 可快速验证模型与自适应阈值的差异；`reset_adaptive_state` 用于在模型切换后清空旧数据。

## 4. 运行与监控
1. **遥测扩展**：在 `_compose_detail_payload` 结果中新增 `model_thresholds`、`model_weight`、`model_latency_ms` 等字段，便于在遥测与事件日志中查看模型贡献度。
2. **日志**：对每次模型调用输出调试日志（包含特征哈希、返回阈值、融合结果）。
3. **告警**：
   - 统计连续失败次数或异常率，在超过阈值时触发 `telemetry.log_event`，提示系统已自动回退。
   - 当模型与自适应阈值差异超过设定倍数时，也可触发提示以便人工复核。

## 5. 验证流程
1. **单元/回放测试**：
   - 为 `ThresholdModelClient` 写桩件，验证策略在模型开启/关闭、超时、返回部分字段等场景下的行为。
   - 检查 `_latest_adaptive_thresholds` 是否记录了模型输入/输出与最终融合结果。
2. **端到端演练**：
   - 在沙箱环境部署阈值服务（可用固定脚本返回值），通过策略服务 API 打开 `enable_threshold_model`。
   - 观察遥测与信号流，确认 `model_thresholds` 字段出现且随模型输出更新。
3. **回滚验证**：
   - 人为让模型超时或返回空响应，确认策略自动记录告警、回退阈值，并且可通过参数接口重新启用。

---

### Testing
⚠️ Tests not run (static documentation task only)
