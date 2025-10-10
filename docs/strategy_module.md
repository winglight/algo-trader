# Strategy 模块设计说明

## 1. 模块目标
- 为策略服务提供统一的运行时配置表示与调度能力。
- 支持配置策略在每天的多个时间段内自动运行，并能根据需要跳过周末。
- 便于前端与管理端读取/修改策略运行时配置。

## 2. 核心组件
- `TimeWindow`：使用 `datetime.time` 表示单个日内时间段，校验开始时间早于结束时间，默认可通过 `TimeWindow.full_day()` 获取全天窗口。
- `StrategySchedule`：维护一组时间窗口与 `skip_weekends` 开关，提供 `is_active_at(datetime)` 判断指定时刻是否允许策略运行。
- `StrategyRuntimeConfig`：策略运行时配置入口，包含策略名称与 `StrategySchedule`，暴露 `is_available()` 和 `update_schedule()` 等便捷方法。

## 3. 使用示例
```python
from datetime import datetime, time
from src.strategy import StrategyRuntimeConfig

config = StrategyRuntimeConfig(name="demo_strategy")
config.update_schedule(
    windows=[(time(9, 0), time(11, 30)), (time(13, 30), time(15, 0))],
    skip_weekends=True,
)

now = datetime.now()
if config.is_available(now):
    print("策略当前可以启动")
else:
    print("策略当前处于休市时段")
```

## 4. 测试策略
- `tests/strategy/test_schedule.py` 覆盖默认全天配置、周末跳过开关、自定义多时间段以及调度更新等场景。
