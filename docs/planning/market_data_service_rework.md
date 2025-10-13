# 任务进度跟踪

| 任务 | 描述 | 状态 | 更新时间 |
| --- | --- | --- | --- |
| T1 | 调整 `MarketDataService` 支持按 symbol 查询及懒加载快照 | 已完成 | 2025-10-13 |
| T2 | 更新订阅与最新数据相关的 REST 接口，按 symbol 参数查询 | 已完成 | 2025-10-13 |
| T3 | 补充/调整单元测试以覆盖新的查询与订阅逻辑 | 已完成 | 2025-10-13 |
| T4 | 更新相关文档，确保使用说明与实现保持一致 | 已完成 | 2025-10-13 |
| T5 | 提供默认合约解析并更新环境生成脚本，确保无需手工配置即可获取行情 | 已完成 | 2025-10-14 |

# Market Data Service Rework Plan

## 背景
当前 Market Data Service 的 `/market/bar/latest`、`/market/ticker/latest` 与 `/market/dom/latest` 接口依赖 `subscription_id` 参数来获取数据。这一实现与最初的设计目标不符：
- REST 查询接口应当能够直接基于 `symbol` 返回最新数据，无需事先订阅。
- 订阅与取消订阅需要通过明确的 API 启动/停止，订阅后再通过 Redis Pub/Sub 推送给主程序和策略服务。
- 历史数据与实时数据需要统一通过 ib_async 接入，确保主程序既可以直接请求，也可以订阅接收推送。

为满足上述要求，需要对现有的 Market Data Service 进行调整。

## 目标
1. **REST 接口直连**：`/market/kline`、`/market/bar/latest`、`/market/ticker/latest`、`/market/dom/latest` 接口均以 `symbol`（及必要的 `sec_type`、`exchange` 等可选参数）为唯一入口，直接返回缓存中的最新结果。当缓存缺失时由服务端主动触发数据拉取，而不是要求客户端提供 `subscription_id`。
2. **显式订阅管理**：新增/保留用于启动与停止订阅的接口，但入参聚焦在 `symbol`（附带合约限定信息），返回值包含订阅启动结果与初始快照，并异步将实时更新推送至 Redis Pub/Sub。
3. **统一数据管道**：历史数据和实时数据均通过 ib_async 完成：
   - 历史 K 线：`ib.reqHistoricalData` + `bars.updateEvent += onBarUpdate`
   - DOM：`ib.reqMktDepthExchanges` 与 `ticker.updateEvent += onTickerUpdate`
   - Ticker：`ib.ticker` 与 `ib.pendingTickersEvent += onPendingTickers`
   - 订阅启动时拉取最新历史数据并缓存，同时启动实时监听；订阅停止时关闭监听并清理缓存。
4. **价格查询与推送复用**：Ticker 接口既提供最新价格查询，也提供实时推送（通过 Redis 频道），主程序只需在收到 Redis 推送后做简单处理即可。

## 方案概述
### 1. 服务内部结构调整
- **索引拆分**：保留 `subscription_id` 内部使用，但新增 `symbol` → `subscription_id` 的映射索引（允许多个合约共用同一 symbol + 不同交易所/货币组合）。REST 查询时根据请求参数派生目标订阅；若未找到，触发一次性数据抓取或主动创建临时订阅。
- **缓存结构**：在原有 `_latest_bar/_latest_dom/_latest_price` 的基础上，引入 `_symbol_cache`（或在查询阶段通过索引定位 subscription）。缓存存储按 subscription 维度维护，REST 查询通过索引定位后返回缓存结果。
- **懒加载支持**：REST 查询若命中缓存直接返回；若未命中且存在已注册但尚未启动的订阅，则触发历史数据拉取与实时监听；若完全未注册，则按需触发一次 `ib_async` 请求获取快照（历史/Ticker/DOM），并可选择是否自动注册短期订阅。
- **内置合约解析**：缺省依赖 `ib_async.Contract` 根据 `sec_type` 自动补全交易所与货币等要素，结合环境脚本生成的默认参数即可构建合约，避免调用方手动调整配置文件。

### 2. API 层改造
- **REST 查询接口**
  - `/market/bar/latest`：改为 `symbol`、`sec_type`、`exchange`、`currency` 等参数，返回最新的 bar 数据；内部调用 `MarketDataService.get_latest_bar_by_symbol(...)`。
  - `/market/ticker/latest`、`/market/dom/latest` 同理。
  - `/market/kline`：沿用历史查询能力，但在找不到缓存时可主动触发历史拉取。
  - 兼容性：保留 `subscription_id` 查询参数用于过渡期的调用方，以自动拆解出 `symbol` 等限定信息。
- **订阅管理接口**
  - `POST /market/subscription/start`：沿用现有字段（symbol、sec_type、exchange、enable_* 等），但返回结果中追加 `symbol` 级别引用信息，供客户端缓存；订阅启动后立即推送历史快照与最新数据。
  - `POST /market/subscription/stop`：允许按 `symbol`+合约属性识别目标订阅，兼容旧的 `subscription_id`。
  - `GET /market/subscription`：展示当前活跃订阅列表（含 symbol、channel、推送配置等）。

### 3. Redis Pub/Sub 推送
- 订阅启动时即发布历史快照与最新数据（bar/ticker/dom）。
- 实时监听事件（`onBarUpdate`、`onTickerUpdate` 等）经节流处理后推送到 Redis 通道，channel 命名规则沿用配置（可在 `MarketDataSubscription` 中覆写）。
- REST 接口用于同步拉取，Redis 通道用于异步推送，两者共享同一份缓存数据。

### 4. 实现步骤
1. **服务层增强**
   - 引入 symbol → subscription 映射工具函数，并提供 `get_subscription_by_symbol`、`ensure_subscription` 等方法。
   - 在 `_handle_*` 事件中同时更新 subscription 缓存与 symbol 索引。
   - 新增 `get_latest_bar_by_symbol`、`get_latest_dom_by_symbol`、`get_latest_ticker_by_symbol` 等方法，内部复用现有缓存与懒加载逻辑。
   - 调整 `_bootstrap_subscription` 支持按需返回初始数据，同时在订阅启动时推送。
   - 内置默认合约工厂，允许在未显式提供合约的情况下根据配置自动构造请求所需的 IB 合约。
2. **API 层更新**
   - 更新 `/market/bar/latest`、`/market/ticker/latest`、`/market/dom/latest` 的参数与调用逻辑。
   - 为 `/market/subscription/stop` 提供 symbol 参数识别（保留对 `subscription_id` 的兼容）。
   - 补充错误处理：当 symbol 未订阅且未启用自动拉取时，返回清晰的 404/409 提示。
3. **主程序对接**
   - 文档中说明主程序如何：
     - 通过 REST 接口直接查询当前价格（ticker），并在需要实时更新时调用订阅启动接口；
     - 订阅成功后监听 Redis 频道获取实时推送。
4. **测试与文档**
   - 单元测试覆盖 symbol 查询路径、订阅启动/停止、Redis 推送节流等场景。
   - 更新 README / 文档，描述新的 API 参数与调用示例，并说明 `scripts/generate_all_envs.sh` 会生成满足默认行情订阅需求的配置文件。

## 风险与注意事项
- **多合约冲突**：同一 symbol 可能对应多个合约，REST 查询时应允许提供 `exchange`、`currency`、`local_symbol` 等附加参数来定位唯一订阅；若仍不唯一，应返回 409 并提示客户端指定更多参数。
- **IB 连接恢复**：需确保在 IB 连接重连后自动恢复订阅，并重新触发历史快照推送。
- **性能与节流**：实时推送需合理设置 throttle，避免 Redis 频道过载；REST 接口的懒加载也应限制频率，防止对 IB API 造成压力。

## 交付物
- 更新后的 Market Data Service 源码与单元测试。
- API 使用说明（REST 参数、Redis 频道、订阅流程示例）。
- 若需兼容旧接口，提供迁移指南或保持向后兼容的参数选项。

