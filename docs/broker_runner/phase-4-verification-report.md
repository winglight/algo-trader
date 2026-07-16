# Phase 4 Alpaca Paper Adapter 验证报告

> 状态：`ONLINE_FUNCTIONAL_VALIDATION_PASS_SOAK_PENDING`
>
> 验证日期：2026-07-15
>
> 验证环境：本地 Docker、Alpaca Paper、IEX
>
> 发布状态：未 push adapters、未发布 package/release、未激活生产 package provider

## 1. 验收结论

Phase 4 的本地实现、真实凭据只读验证、行情 shadow 和受限 Paper 订单闭环已经通过，可以进入 Phase 5 设计审核。

本次验证证明：

- Broker Runner 能以 `alpaca_paper` profile 启动并保持 `ready`；
- Account、positions、资产资格、历史行情、实时 quote/trade、订单、取消、成交、对账均可用；
- 美股/ETF 能力正常，Futures、Options、DOM、scanner 等不支持能力返回稳定拒绝；
- Market Data、Risk 和 Orders 能正确处理 adapter capability，而不是产生持续 500/retry storm；
- Paper 测试结束后 open orders 为 0，AAPL 净持仓为 0，仅保留测试前已经存在的 TSLA 1 股持仓；
- 2026-07-15 16:20 UTC 之后 Broker Runner、Market Data、Orders、Risk 日志未出现新增 ERROR。

完整交易日 soak、远程 push、package/release 发布和生产 provider 激活仍未执行，因此本报告不宣称生产就绪。

## 2. 环境与配置验证

- Broker SDK：`1.0.0`，本地 editable 安装；
- Alpaca SDK：`alpaca-py==0.43.5`；
- Alpaca adapter：`0.1.0`，本地 editable 安装；
- `pip check`：PASS；
- active profile：`alpaca_paper`；
- environment：`PAPER`；
- data feed：`iex`；
- profile registry：启用，`sim`、`ibkr_paper`、`alpaca_paper` 已登记；
- credential 未写入日志、报告或 API 响应。

服务重启全部通过 service-watchdog HTTP action 完成，没有由业务服务直接调用 Docker API/CLI。

## 3. 只读与行情验证

| 验证项 | 结果 |
| --- | --- |
| `/readyz` 与 active adapter identity | PASS |
| account summary / PnL / positions | PASS |
| AAPL asset qualification | PASS |
| market snapshot | PASS |
| historical bars | PASS |
| open/completed orders 与 executions | PASS |
| Futures / Options / DOM / scanner / historical ticks 拒绝 | PASS，稳定 capability error |
| TSLA realtime latest price | PASS，运行采样 source lag 约 1 秒 |
| quote + trade + bar 共享 stock-data WebSocket | PASS |
| Alpaca Basic/IEX connection limit | PASS，修复后未再出现 `connection limit exceeded` |

Alpaca live bars 只支持 1 分钟。系统不做隐式重采样或周期 fallback；5m/1d 订阅可取得对应 historical bars，但 live stream 被明确标记为 unsupported。

## 4. Paper 订单闭环

| 本地订单 ID | 场景 | 结果 |
| ---: | --- | --- |
| 7948 | AAPL 1 股、1 USD DAY 限价单 | 首次暴露 UUID cancel bug；远端挂单已人工二次取消并清零 |
| 7949 / 7950 | AAPL 1 股市价买入/卖出 | 两端均 Filled，long round-trip 完成 |
| 7951 | UUID cancel 修复后的 AAPL 限价单 | Submitted → Cancelled；远端 open orders=0 |
| 7952 | AAPL GTC stop，远离市价 | Submitted → Cancelled |
| 7953 | AAPL GTC stop-limit，远离市价 | Submitted → Cancelled |
| 7954 / 7955 | AAPL 1 股做空/回补 | 两端均 Filled，short round-trip 完成 |

最终状态：

- Alpaca Paper open orders：0；
- AAPL position：0；
- 原有 TSLA position：1，未被测试改变；
- 未发送 Futures、Options、crypto 或 Live 订单。

## 5. 在线验证发现并修复的问题

### 5.1 Asset status 兼容

官方 SDK 使用 `Asset.status=AssetStatus.ACTIVE`，原实现只识别测试 fixture 的 boolean `active`。

修复：统一读取 boolean 或官方 enum status，并增加官方 SDK compatibility test。

### 5.2 Alpaca stock-data WebSocket 连接上限

原实现为 bars、quotes、trades 的每个订阅分别创建 `StockDataStream`，realtime price 本身就占用 quote/trade 两条连接，叠加 Market Data 后触发 Basic 连接上限。

修复：

- 每个 adapter 只维护一个共享 stock-data WebSocket；
- bars/quotes/trades 通过 symbol/kind 多路复用到独立有界队列；
- 最后一个消费者关闭后取消对应 native subscription；
- adapter close 时统一停止连接和线程；
- 增加多消费者、单 native subscription、unsubscribe 的自动测试。

### 5.3 capability 被当作临时系统故障重试

Market Data 会反复重试 Alpaca 不支持的 Futures 和 live bar size，Risk 每 5 秒重建同一 Futures subscription，形成大量错误日志和请求。

修复：

- `*_not_supported` / `unsupported_broker_capability` 作为稳定业务能力拒绝；
- Market Data 对该 stream 标记 unsupported，不再 transient retry；
- contract qualification 首次得到稳定 capability rejection 后立即停止，不再遍历 IB exchange candidates；
- subscription API 映射为 HTTP 409，而不是 500/错误的 IB qualification 422；
- Risk 缓存当前进程内的 incompatible subscription，adapter/service 重启后重新评估；
- 不启用 fallback，不把 Futures 转成股票，不聚合不支持周期。

### 5.4 latest price transport 与 manifest

Market Data 默认通过 1 秒 live bar 生成 latest price，但 Alpaca 只支持 1 分钟 live bar。

修复：Alpaca manifest 显式声明：

- `liveBarSizes=["1 min"]`；
- `latestPriceStream="realtime_price"`。

Market Data 按 manifest 事前选择 quote/trade realtime price transport，不通过失败后 fallback。TSLA latest price 已实际持续推送。

### 5.5 Broker protocol 空 end time 触发 500

Market Data 使用空字符串表示“当前时间”，Alpaca `duration_window` 把空字符串直接交给 `datetime.fromisoformat`，导致 historical-bars 500。

修复：空字符串与 `None` 同义，统一取 UTC now，并增加协议回归测试。

### 5.6 股票 contract identity 不完整

Alpaca qualification 未返回 `localSymbol` / `tradingClass`，Risk 将 TSLA position 的 `local_symbol=TSLA` 与行情的空 local symbol 判为不匹配。

修复：股票 qualification 返回稳定的 symbol/localSymbol/tradingClass identity；重启后不再出现新的 price/position mismatch storm。

### 5.7 Orders 只接受整数 broker order id

`OrderExecutionService._resolve_broker_identifier()` 强制把 broker identifier 转为 int，导致 Alpaca UUID 被判定为“无外部标识”，本地提前标记 `ApiCancelled`，但没有向 Alpaca 发送取消请求。

修复：

- broker identifier 统一为字符串；
- 只使用 `adapter_order_id`，不再拿 `client_order_id` 或 `parent_order_id` 冒充 broker namespace；
- IB 数字 ID 仍以字符串兼容传递；
- UUID cancel 自动测试和真实 Paper 回归均通过。

### 5.8 Alpaca 成交未更新 PnL / commission

Alpaca Paper 股票成交不提供 IB 风格的 commission report/realized PnL；同时实时成交 UUID 与 activities 回补 ID 使用不同格式，reconciliation 会把同一成交累计两次。

修复：

- adapter metadata 明确声明 Paper 美股权威零佣金和 `matched_fill_ledger_v1` PnL 模型；
- Orders 只对明确声明 `authoritativeZero` 的 adapter 接受 `commission=0.0`，IB 零值占位保护保持不变；
- 平仓 PnL 根据已归因的开仓成交、平仓成交价、数量和 adapter 明确提供的 multiplier 确定性计算；
- activities 的 `timestamp::execution_uuid` 归一化为实时成交 UUID；
- 聚合层对已经存在的复合 ID/UUID 重复成交按同一 execution 去重，不修改历史行；
- adapter accounting extensions 在 reconciliation 时合并到订单 metadata，支持重新计算。

在线回填结果：

- 7949/7950 long round-trip：每单 `commission=0.0`，平仓 `PnL=-0.07`；
- 7954/7955 short round-trip：每单 `commission=0.0`，回补 `PnL=-0.64`；
- 四笔成交的 `filled_quantity` 均为 1，不再重复累计为 2。

### 5.9 成交后依赖手动 sync / 平仓订单未识别

根因是 Orders 的 buffered flush 先持久化并推送 `Filled`，成交归因和本地 PnL 计算没有在该发布链路中完成；同时 `orders.status` 载荷没有包含 `position_effect`。非显式 exit submission 即使可以与开仓成交配对，也不会被页面识别为平仓。

修复：

- buffered fill 持久化后立即执行成交归因和 adapter 声明的 accounting model；
- accounting 完成后重新读取完整订单，再发布 `orders.status` / `orders.fill`，不再要求用户点击 sync；
- 根据实际 matched entry quantity 推断 `CLOSE`，超出 matched quantity 的反向成交推断为 `REVERSE`，显式 `REDUCE` 保持不变；
- `orders.status` 增加 `position_effect`、`position_side`、开仓时间和 entry attribution 字段，页面收到后可立即刷新平仓标签；
- 手动 sync 仍保留为显式 reconciliation 工具，不再作为正常成交更新的必要步骤。

由于验证时美股市场已闭市，实时新成交由自动测试验证发布顺序；现有 Paper round-trip 使用一次 reconciliation 回填验证历史订单的平仓类型，后续新成交不需要该操作。

## 6. 自动测试证据

| 范围 | 结果 |
| --- | --- |
| Alpaca adapter package 全量 | 39 passed |
| Market Data latest-price/capability focused | 4 passed |
| Risk subscription + price matching focused | 30 passed |
| Orders UUID/no-identifier/market-timeout focused | 4 passed |
| Orders accounting/attribution/repository focused regression | 75 passed |
| Orders 全量 | 159 passed |
| Alpaca adapter source regression（无官方 SDK 的 py311 环境） | 38 passed, 1 skipped |
| Market Data subscription route capability mapping | 2 passed |
| Python compile | PASS |

补充全文件 Market Data routes 回归仍存在两个与本次修改无关的既有时间/缓存假设失败：

- cached historical test 预期不补拉，但当前实现合并了 provider 数据；
- timeout test 预期不调用 IB fetch，但当前实现会调用一次。

这两个既有测试未被跳过或计入 PASS，后续应独立校准测试预期。

## 7. 日志与最终运行状态

最终运行检查：

- Broker Runner：ready，active adapter=`alpaca_paper`；
- Market Data：health ok，provider/indexer/broker/streams 均正常；
- Risk：health ok，Redis 正常；
- Orders：UUID cancel 已加载并在线验证；
- 16:20 UTC 后四个相关服务无新增 ERROR；
- 未再出现 `connection limit exceeded`；
- Alpaca TradingStream 曾记录官方 SDK 的 websocket 自恢复 warning，连接随后保持 ready，未产生订单丢失或未解释持仓。

## 8. Git、发布与剩余限制

当前修改仍位于本地核心仓库和 `adapters` submodule 工作树，未执行：

- adapters 远程 push；
- 核心仓库 commit/push；
- wheel/package tag/GitHub release/PyPI 发布；
- 完整交易日行情与订单 soak；
- 生产 package provider 激活。

这些操作仍需各自授权。Phase 5 只应先生成并审核受控 adapter 切换后端方案，不得把本次在线测试授权扩展为发布授权。
