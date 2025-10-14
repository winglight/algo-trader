# 价格归一化改造清单（方案 B）

| 模块                     | 负责人 | 状态   | 备注 |
|--------------------------|--------|--------|------|
| 行情服务归一化逻辑       | AI     | 已完成 | 市场推送/HTTP 均输出归一化价格 |
| 主服务聚合层调整         | AI     | 已完成 | MarketDataServiceClient 接入归一化元数据并兜底旧格式 |
| 账户/持仓数据归一化      | AI     | 已完成 | Account 服务输出归一化均价并标注 price_scale |
| 风控服务与模型同步改造   | AI     | 已完成 | RiskStateStore 与订阅逻辑支持 price_scale 兜底归一化 |
| WebSocket/Redis 推送验证 | AI     | 已完成 | Redis 转推与 WebSocket ACK 注入 price_scale 并兜底旧格式 |
| 测试与回归               | AI     | 已完成 | 扩展 server 风控代理回归测试覆盖规则价格缩放 |
| 文档更新与部署计划       | AI     | 已完成 | 发布 Runbook、更新集成文档与 Dashboard 计划 |

## 1. 现有数据出口梳理

### 1.1 行情 HTTP 接口
- `src/server/routes/market.py` 通过 `MarketDataServiceClient` 暴露 `/market/price`、`/market/ticker/latest`、`/market/dom/latest` 等接口，当前直接转发 `src/server/market_data.py` 的原始行情字段。需要在服务端返回前统一缩放派生字段。 【F:src/server/routes/market.py†L189-L213】
- `MarketDataPriceResponse.from_ticker()`、`_derive_price_from_ticker()` 以及 `MarketLatestTickerResponse`/`MarketLatestDOMResponse` 的字段直接使用 IB 原始价格，需要在此阶段注入归一化逻辑，避免前端重复计算。 【F:src/server/market_data.py†L803-L858】【F:src/server/market_data.py†L670-L705】

### 1.2 账户 / 持仓接口
- `AccountPositionsResponse` 将 IB 的 `avg_cost`、`position` 透传到前端；`/api/account/positions`、订单辅助接口 `_find_position()` 也依赖这些值，需要在聚合层统一做价格倍率修正。 【F:src/server/account.py†L53-L139】【F:src/server/routes/orders.py†L61-L134】
- Redis 推送的账户持仓快照同样出自该聚合结果，会被前端和风险服务消费，因此必须和 HTTP 输出保持一致。发布逻辑位于 account 服务及 `RiskStateStore.update_positions()`。 【F:src/risk_service/state.py†L48-L90】

### 1.3 风控接口与模型
- 风控规则的 `stop_loss_price`、`take_profit_price`、`stop_loss_offset` 等字段会经由 `/risk/rules` 系列接口传递，需要在序列化前做归一化，以保证弹窗表单得到真实价格。 【F:src/server/risk.py†L74-L136】【F:src/server/routes/risk.py†L33-L120】
- 已在 `RiskServiceClient` 中集中处理风控规则价格字段的缩放，并附带 `price_scale` 元数据给前端和策略页面复用。 【F:src/server/risk.py†L102-L211】
- 风控评估接口 `PositionEvaluationRequest`/`OrderEvaluationRequest` 及 `RiskService` 内部的 `PositionRiskContext`、`PriceState.best_price()`、`compute_unrealized_pnl()` 都假设输入已经是最终价格。统一缩放后要同步调整风险服务的 Redis 订阅、缓存与计算。 【F:src/server/risk.py†L181-L212】【F:src/risk_service/state.py†L12-L107】【F:src/risk_service/subscribers.py†L78-L143】

### 1.4 WebSocket / Redis 推送
- WebSocket ACK 中内嵌的 `market.ticker` 快照直接复制 downstream 服务的值；Redis 转推逻辑在 `forward_redis_events()`，会把 `market.ticker`、`market.dom`、`market.bar` 事件广播到前端。必须在推送前写入归一化后的数值。 【F:src/server/routes/websocket.py†L168-L214】【F:src/server/websocket.py†L150-L214】
- 行情微服务 `src/market_data/service.py` 在 `_serialize_price_tick()`、`_serialize_dom_snapshot()`、`_serialize_bar_update()` 等函数内构造 Redis/HTTP 共享的 payload，是做价格缩放的最佳切入点，可利用合约元数据一次性修正 `bid`/`ask`/`mid_price`/`last` 及 DOM 队列的 `price`。 【F:src/market_data/service.py†L1724-L1837】【F:src/market_data/service.py†L1856-L1888】

### 1.5 其他消费方
- 风险服务通过 `RiskService.resolve_market_price()`、`RiskDataMonitor._consume_prices()` 消费 `market.ticker`，并缓存于 `PriceState`，需要保证订阅侧不再自行除以倍数。 【F:src/risk_service/service.py†L222-L254】【F:src/risk_service/subscribers.py†L78-L133】
- 前端和 demo 仪表盘仅做展示，计划完成后应删去或废弃所有“除以 2”相关格式化逻辑，改为直接渲染后端数值。

## 2. 改造方案与步骤

1. **建立合约价格元数据与归一化工具**
   - 新增 `pricing` 工具模块（建议位于 `src/common/pricing.py` 或 `src/market_data/pricing.py`），加载合约表/配置，提供 `normalize_price(symbol, raw_price)`、`normalize_dom_levels()` 等函数，并支持 multiplier / price factor 配置。
   - 预置常见合约（如 ES、NQ、CL、6E、ZN 等）倍数，可从现有 `metadata` 或新增配置文件加载，允许通过环境变量扩展。

2. **行情微服务统一归一化**
   - 在 `_serialize_price_tick()`、`_serialize_dom_snapshot()`、`_serialize_bar_snapshot()`、`_serialize_bar_update()` 内调用新工具，对 `bid`、`ask`、`last`、`open`、`high`、`low`、`close`、`mid_price`、DOM `price` 等字段缩放。
   - `_derive_price_from_ticker()` 与 `MarketDataPriceResponse.from_ticker()` 复用该逻辑，确保 HTTP `/market/price` 返回最终价格。
   - 更新/新增单元测试覆盖指数期货、外汇等不同乘数，验证 Redis 推送与 HTTP 输出保持一致。

3. **主服务聚合层同步调整**
   - `MarketDataServiceClient` 侧不再额外处理缩放，仅透传已归一化结果；但需在 `MarketDataPriceResponse`、`MarketLatestTickerResponse` 中记录 `price_scale` 元数据（便于前端显示提示）。
   - WebSocket ACK 与 `forward_redis_events()` 保留原结构，但新增防御逻辑：当发现旧格式 payload（缺少 `normalized` 标识）时退回兜底转换，避免部署期间出现空窗。

4. **账户 / 风控聚合层**
   - 在 Account 服务聚合代码中引入同一归一化工具，对 `avg_cost`、`market_price`（如果有）做缩放，并向 Redis 推送带标识的最终价格。
   - 风控规则读写时，将所有价格/offset 字段在入库前转为原始倍数、出库时再归一化，以兼容已有数据；必要时提供迁移脚本。

5. **风险服务改造**
   - `RiskStateStore.update_price()`/`update_positions()` 假定输入已归一化，仅保留验证逻辑；`PriceState.best_price()` 无需再处理缩放，但可以记录 `scale_hint` 便于诊断。
   - `RiskDataMonitor`、`RiskService.resolve_market_price()`、`compute_unrealized_pnl()` 保持现有公式，但需要增加针对旧格式的兼容处理（部署期间检测 `payload.get("price_scale")`）。

6. **前端与 Demo 清理（跟进任务）**
   - 待后端完成并验证后，移除 `formatPriceWithTick` 等除以 2 的 hack；该步骤不在本次提交内，但需记录为后续任务。

7. **验证与回归**
   - 单元测试：`pytest tests/market_data`, `pytest tests/server/test_routes.py::test_get_latest_price` 等，新增针对归一化工具的测试。
   - 集成测试：使用模拟行情推送验证 Redis/WebSocket/HTTP 输出一致；若条件允许，编写 e2e 测试覆盖 `RiskDataMonitor` 对归一化后的数据处理。
   - 文档更新：补充 `docs/market_data_service/market_data_service_integration.md`、`docs/dashboard_fix_plan.md` 中关于价格倍数的说明，记录统一规则与配置入口。

## 3. 风险与回滚预案
- 需确保部署顺序：先上线行情服务与风险服务的归一化逻辑，再发布主服务与前端，否则前端可能短暂显示放大价格。为此在推送 payload 中加入版本标识，允许消费者在缺失时执行旧逻辑。
- 若归一化配置缺失导致价格为 `None`，应提供回退（维持原始值并记录告警），避免行情中断。

## 4. 发布节奏与运维 Runbook

1. **部署前准备**
   - 在 `config/pricing/` 目录下核对所有合约的 `price_scale`、`tick_size` 配置，确保与最新交易所乘数一致。
   - 运行 `pytest tests/market_data/test_service.py -k normalizer` 与 `pytest tests/server/test_websocket_forwarding.py -k price_scale`，再次验证归一化倍数覆盖指数/能源/外汇合约。
   - 通知前端团队部署窗口，确认前端将在发布后移除临时“除以 2”逻辑，避免重复缩放。

2. **分阶段上线顺序**
   - **阶段 A**：发布行情服务与风险服务镜像。观察 `market_data` 与 `risk_service` Pod 日志，确认 `PriceNormalizer` 初始化成功且 Redis 推送含 `price_scale` 字段。
   - **阶段 B**：更新主服务（Server）并重启 WebSocket 转发进程，验证 ACK Snapshots、`/api/market/*`、`/api/account/positions` 响应都含归一化价格。
   - **阶段 C**：待前两阶段运行 30 分钟无误后，通知前端发布最新版本，移除历史折半逻辑。

3. **验收清单**
   - 在 staging 环境执行一次 Redis 订阅（`redis-cli SUBSCRIBE market.ticker`），确认 `price_scale=1` 或匹配配置值，`last`、`bid`、`ask` 与中台展示一致。
   - 登录 Dashboard，核对 MNQ、ES、CL 等不同乘数合约的 `Average Cost`、`Last Price`、Risk Rule SL/TP 输入框是否显示真实价格。
   - 在风险服务 UI 触发一次 `PositionEvaluation`，确认返回的 `unrealized_pnl` 与 Account 服务一致。

4. **回滚策略**
   - 若归一化导致前端大面积报错，可在配置中将对应合约 `price_scale` 设置为 `1` 并重启服务，实现快速关闭。
   - 如需完全回滚，按逆序重启旧版本镜像，并通过 Redis 切换回旧的推送频道；由于前端仍具备旧版兜底逻辑，回滚窗口内页面仍能显示价格。

5. **监控与告警**
   - 扩展 Prometheus 指标 `price_normalizer_normalized_total`、`price_normalizer_fallback_total`，对异常倍数及时告警。
   - Kibana 中新增 saved search：`price_scale:"" OR normalized:false`，若出现空值或缺失标识，立即排查对应服务日志。

