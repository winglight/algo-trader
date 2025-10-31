# DomMomentumStrategy 机器学习信号过滤使用指南

## 1. 功能概览
`DomMomentumStrategy` 支持在生成买卖信号前调用可选的机器学习过滤器。过滤器接收一组盘口与自适应阈值特征，返回 `[0.0, 1.0]` 的置信度；当结果低于参数指定的阈值或调用超时时，策略会跳过下单并输出日志及遥测指标。

## 2. 实现 ML 过滤器
1. **编写过滤器函数**：函数签名需接受 `Mapping[str, float]`，返回浮点数或可等待对象（如异步 HTTP 调用）。返回值应归一化到 `[0, 1]`；策略内部会自动裁剪异常值。
   ```python
   async def dom_ml_filter(features: Mapping[str, float]) -> float:
       # 这里可以调用内部模型或外部推理服务
       probability = await my_model.predict(features)
       return float(probability)
   ```
2. **错误处理**：若函数抛出异常或耗时超过超时时间，策略会记录日志并跳过交易，无需额外包装。

## 3. 将过滤器注入策略
- **单实例/测试场景**：在创建 `DomMomentumStrategy` 后调用 `set_dependencies(ml_signal_filter=dom_ml_filter)`，框架会校验依赖可调用并存入实例属性。
- **服务化部署**：通过 `StrategyManager.set_shared_dependencies(ml_signal_filter=dom_ml_filter)` 将过滤器作为共享依赖注入，所有注册策略都会自动获得该过滤器。
- **持久化配置**：使用 `StrategyRegistry` 载入数据库或文件中的策略配置时，`parameters` 字段会传递到策略实例，可结合上一步的共享依赖一起生效。

> 提示：`DomMomentumStrategy.__post_init__` 会在缺少 `ml_signal_filter` 时填充 `None`，因此即便先载入持久化策略也不会抛异常，后续注入依赖即可。

## 4. 配置关键参数
| 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `ml_probability_threshold` | 过滤器返回值需高于该阈值才能下单 | `0.55` |
| `ml_features` | 传递给过滤器的特征名单；留空则发送全部可用特征 | `("imbalance", "normalized_imbalance", "adaptive_threshold", "volatility_scale", "threshold_multiplier", "quantity_scale", "total_depth")` |
| `ml_timeout` | 等待异步过滤器的秒数，0 表示不设超时 | `0.3` |

这些参数既可通过管理端 UI 或配置文件修改，也可以在运行中调用 `apply_parameter_updates` 更新；加载时会自动归一化并落地到实例属性。

## 5. 特征载荷
策略默认组装以下特征并根据 `ml_features` 过滤后传入模型：
- `imbalance`
- `normalized_imbalance`
- `adaptive_threshold`
- `volatility_scale`
- `threshold_multiplier`
- `quantity_scale`
- `total_depth`
- 额外的 one-hot regime 与方向：`regime_low`、`regime_normal`、`regime_high`、`side_sign`

如配置列表为空或筛选后无特征，会自动回退到完整特征集。

## 6. 运行时行为与监控
- 过滤器可同步或异步执行；如返回协程且设置了 `ml_timeout > 0`，策略会使用 `asyncio.wait_for` 控制等待时间。
- 触发超时、异常或非法概率值时，会写入 WARNING/ERROR 日志并跳过下单。
- 当概率低于阈值时输出 INFO 日志，同时终止信号。
- 成功通过过滤后，概率与阈值、实际使用的特征会记录在 `StrategySignal.metadata` 中，方便后续审计或回测。

## 7. 验收清单
1. 在策略实例或管理器层面注入 `ml_signal_filter`，确认无启动异常。
2. 通过参数接口将 `ml_probability_threshold` 等配置落地并查看 `describe_parameters` 输出或持久化配置，确保更新生效。
3. 触发一笔满足条件的行情事件，验证过滤器收到预期特征、概率写入 `signal.metadata`，以及日志中能看到低概率或超时的拦截记录。
