# IB 接口调用方式清单

本清单汇总了后端直接与 IB 网关交互的方法，说明它们使用的 IB API 是同步还是异步，以及同步调用如何通过线程封装为异步执行。

## src/ib/client.py — `IBAsyncClient`

| 方法/场景 | IB API 类型 | 执行方式 | 说明 |
| --- | --- | --- | --- |
| `connect` (L94-L137) | `IB.connectAsync` 异步方法 | 直接 `await` | 通过异步 `connectAsync` 建立连接，受连接锁保护。 |
| `disconnect` (L139-L157) | `IB.disconnect` 同步方法 | `await asyncio.to_thread(...)` | 断开连接时将同步断开调用放到线程执行，避免阻塞事件循环。 |
| `_execute_with_reconnect_sync` (L649-L668) | 任意同步调用 | `asyncio.to_thread(_run_with_new_event_loop, ...)` | 统一的同步调用执行器：在后台线程中创建新的事件循环来满足 `ib_async` 同步 helper 的需求。 |
| `_run_with_new_event_loop` (L697-L713) | 同步 helper | 在线程中新建事件循环 | 为同步 helper 执行提供事件循环并清理。 |
| `get_account_summary` (L184-L202) | `accountSummaryAsync` | `_run_with_ib_async` | 完全异步执行，不需要线程封装。 |
| `get_positions` (L207-L226) | `reqPositionsAsync` | `_run_with_ib_async` | 使用异步接口获取持仓。 |
| `place_stock_order`/`place_future_order` → `_submit_order`/`_place_order` (L228-L244, L621-L641) | `placeOrder` 同步方法 | `_run_with_ib` → 线程执行 | 订单通过同步 API 提交，在后台线程执行并返回 `OrderResult`。 |
| `cancel_order` (L246-L266) | `cancelOrderById` / `cancelOrder` 同步方法 | `_run_with_ib` → 线程执行 | 取消订单时根据可用 API 调用同步取消方法，在后台线程运行。 |
| `get_historical_data` (L268-L298) | `reqHistoricalDataAsync` | `_run_with_ib_async` | 请求历史 K 线使用异步接口。 |
| `get_historical_ticks` (L300-L338) | `reqHistoricalTicksAsync` | `_run_with_ib_async` | 历史逐笔数据通过异步接口请求；异常时转为 `IBMarketDataError`。 |
| `stream_historical_bars` 订阅 (L340-L410) | `reqHistoricalDataAsync` | `_run_with_ib_async` | 使用异步流式订阅历史数据；取消时调用 `_run_with_ib_async` 包裹的 `ib.cancelHistoricalData`。 |
| `stream_market_depth` (L412-L463) | `reqMktDepthExchanges`/`reqMktDepth`/`cancelMktDepth` 同步方法 | `_run_with_ib` → 线程执行 | 市场深度订阅/取消依赖同步 API，全部放到后台线程执行。 |
| `stream_real_time_price` (L464-L535) | `reqMktData`/`cancelMktData` 同步方法 | `_run_with_ib` → 线程执行 | 实时行情订阅与取消使用同步接口，通过线程封装。 |
| `stream_tick_by_tick_data` (L536-L602) | `reqTickByTickData`/`cancelTickByTickData` 同步方法 | `_run_with_ib` → 线程执行 | 逐笔行情订阅与取消使用同步接口，通过线程封装。 |
| `qualify_contract` (L603-L619) | `qualifyContractsAsync` | `_run_with_ib_async` | 合约补全使用异步接口，并对连接异常进行转换。 |

## src/dom/depth_subscriber.py — `DepthSubscriber`

| 方法/场景 | IB API 类型 | 执行方式 | 说明 |
| --- | --- | --- | --- |
| `_start_depth_stream` (L184-L212) | `IB.reqMktDepth` 同步方法 | `asyncio.to_thread(connection_manager.run_in_connection_thread, ...)` | 在 IB 连接线程中执行同步订阅，并通过 `asyncio.to_thread` 在协程内等待，避免阻塞。 |
| `_cancel_depth_stream` (L223-L241) | `IB.cancelMktDepth` 同步方法 | `asyncio.to_thread(connection_manager.run_in_connection_thread, ...)` | 取消订阅同样在连接线程同步执行，由外层协程线程化等待。 |

