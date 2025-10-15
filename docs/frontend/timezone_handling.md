# 前后端时区处理方案

本文档总结了项目中时间字段的标准化策略，以及前端展示时的处理方案。

## 后端约定

* 所有由策略服务生成的事件时间均使用 UTC 时区。策略服务内部统一使用 `datetime.now(timezone.utc)` 生成时间戳，避免出现无时区的 `datetime.utcnow()`。例如策略默认订单回调和绩效服务时钟都已经更新为 UTC aware 的实现。【F:src/strategy/resources.py†L5-L6】【F:src/strategy/resources.py†L172-L204】【F:src/strategy/metrics.py†L17-L23】【F:src/strategy/metrics.py†L139-L147】
* 策略模板在处理实时 DOM 指标时也改为使用 UTC 时间，确保后续聚合出的信号均带有明确时区信息。【F:src/strategies/templates.py†L1-L36】【F:src/strategies/templates.py†L1028-L1056】
* 市场数据接口在落盘和聚合时会将时间统一转换为 UTC，并输出 ISO8601 字符串。`_aggregate_fallback_records` 等函数在序列化时使用 `datetime.isoformat()`，因此前端收到的时间会包含 `Z` 或显式偏移量。【F:src/market_data/routes/market.py†L180-L246】

## 前端时间标准化

* 新增了 `normalizeTimestampToUtc` 工具方法，用于把所有服务返回的时间字符串规范化为带 `Z` 的 ISO8601（UTC）格式。该方法能处理缺失时区、使用空格分隔日期与时间或带自定义偏移量的场景，无法解析的字符串会返回 `null`。【F:frontend/src/utils/timezone.ts†L1-L36】
* 市场行情相关的 API/实时归一化逻辑会在入库时调用该工具，保证 `MarketBar`、行情可用区间、Ticker 等对象的时间字段始终使用 UTC ISO 格式。【F:frontend/src/services/marketApi.ts†L1-L53】【F:frontend/src/services/marketApi.ts†L250-L301】【F:frontend/src/services/marketNormalization.ts†L1-L124】
* 策略相关数据（订单、绩效点、K 线蜡烛、信号等）同样会在转换阶段统一到 UTC ISO 格式，避免因为缺失时区信息导致排序或展示错误。【F:frontend/src/services/strategyApi.ts†L1-L25】【F:frontend/src/services/strategyApi.ts†L621-L848】
* 以上归一化逻辑配有单元测试覆盖常见时间字符串格式，确保工具方法在各种输入下表现一致。【F:frontend/src/features/dashboard/components/MarketMonitorPanel.test.tsx†L1-L215】

## 页面展示与本地化

* 统一后的 UTC ISO 时间在渲染时使用浏览器的 `Date` 与 `toLocaleString/TimeString` 转换为用户本地时区。例如市场监控面板中的 K 线图 `formatTime` 方法通过 `new Date(timestamp)` 生成时间对象，从而在 X 轴上按浏览器本地时区展示刻度。【F:frontend/src/features/dashboard/components/CandlestickChart.tsx†L24-L60】【F:frontend/src/features/dashboard/components/CandlestickChart.tsx†L320-L356】
* 其他时间展示（如可用区间提示、信号时间等）也依赖 `Date` 本地化输出，因此后端和归一化层保证 UTC ISO 字符串即可满足本地化展示需求。【F:frontend/src/features/dashboard/components/MarketMonitorPanel.tsx†L120-L180】【F:frontend/src/features/dashboard/components/MarketMonitorPanel.tsx†L1036-L1096】

## 开发规范

1. **新增后端时间字段**：优先使用 `datetime.now(timezone.utc)` 并在序列化时输出 `isoformat()`，避免返回无时区的字符串。
2. **新增前端数据映射**：在解析服务返回的对象时，使用 `normalizeTimestampToUtc` 处理所有时间字符串；无法解析的记录应被忽略或降级处理。
3. **前端展示**：需要显示在页面上的时间应通过 `Date` 对象转换为本地时间，禁止手工拼接字符串表示时区。

通过以上约定，可确保策略绩效、市场行情等模块的最新时间在前端正确对齐浏览器本地时区，同时消除由于缺失时区信息导致的 K 线显示滞后问题。

