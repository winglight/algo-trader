# Futures subscription returns empty snapshots

When `/market/subscription` shows an entry such as `MNQ` but the
`/market/bar/latest`, `/market/ticker/latest`, or `/market/dom/latest` endpoints keep
responding with `404` errors ("No … data available for symbol"), the market data
service was able to register the subscription but never cached any snapshots.

## ACK delivers only partial snapshots

When the WebSocket ACK contains only `snapshots.dom`, `snapshots.ticker`, or a
single `snapshots.bars` entry, the dashboard now rehydrates the Redux store
immediately so DOM, ticker, and candlesticks render without waiting for an
additional push. If the UI still appears empty after receiving the ACK, collect
the browser console logs that start with `[MarketRealtime]`—they include the
normalized symbol, topics, and whether each snapshot (DOM/Ticker/Bars) was
applied. Also capture the network response body of the ACK frame. Support can
compare those logs with the fallback HTTP subscription (triggered automatically
when ACK data is missing) to identify which payload field was malformed or
omitted.

## Root symbol alignment between ACK and live pushes

Depth and bar snapshots sometimes arrive with only the root symbol (for example
`MNQ` instead of `MNQM4`). The dashboard now compares the normalized root when
ingesting WebSocket ACK payloads and subsequent realtime pushes. When the root
matches the selected contract we still hydrate the DOM, ticker, and bar series
instead of discarding the frame. The console log entry starting with
`[MarketRealtime] applyAckSnapshot` includes both the raw symbol and the derived
root so support can confirm whether the payload matched the selected contract.

If an ACK arrives without the topics that the UI requested, the dashboard calls
`refreshSubscription()` again while showing a "等待订阅" banner in the chart header
so the user understands that data is still pending. Collect the console logs
around that banner and verify the topics array reported in the
`setMarketSubscriptionPending` action—they should include `ticker`, `dom`, and
`bars`. Missing topics indicate an upstream subscription issue, while repeated
"等待订阅" hints with no ACK typically mean the IB gateway never acknowledged the
request.

The `MarketDataService` keeps active subscriptions in memory via
`list_active()`【F:src/market_data/service.py†L408-L411】. However, snapshots are only
recorded when the upstream Interactive Brokers (IB) client successfully returns
historical bars or live updates. During bootstrap the service tries to load
historical bars through `IBAsyncClient.get_historical_data()`; if that call fails the
exception is logged, an empty history is stored, and `_latest_bar` remains unset, so
subsequent `GET /market/bar/latest` calls raise the 404 error shown above while
the WebSocket ACK exposes empty `snapshots.historical.bars` entries.【F:src/market_data/service.py†L431-L465】【F:src/market_data/routes/subscription.py†L248-L264】
The same pattern is used for DOM and ticker updates: `_run_dom_stream()` and
`_run_price_stream()` catch any IB errors, log them, and retry without populating the
cache, so both the latest endpoints and the ACK's `snapshots.dom` / `snapshots.ticker`
entries remain empty, causing the API to keep returning `404`.【F:src/market_data/service.py†L96-L171】【F:src/market_data/service.py†L542-L559】【F:src/market_data/routes/subscription.py†L267-L363】

For futures contracts the default configuration expects exchange `CME`; this is
encoded in `MarketDataServiceSettings.default_future_exchange`.【F:src/market_data/config.py†L85-L109】
When a request overrides the exchange with `SMART`, `_default_contract_factory()`
passes that directly to IB, which rejects the historical and streaming requests for a
futures contract, triggering the failure paths described above.【F:src/market_data/service.py†L875-L915】
Removing the override (so the default `CME` exchange is used) or supplying the
correct contract metadata (expiry, trading class, etc.) allows the subscription to
return data normally.

## "Unknown contract" warnings

If the IB gateway logs a warning similar to

```
Unknown contract: Future(symbol='MNQ', exchange='CME', currency='USD', localSymbol='MNQ')
```

it means the contract metadata that we sent to IB is incomplete. The
`FutureOrderRequest` helper populates the contract by passing the `symbol` and any
optional fields you provide straight into `ib_async.Future(...)`. When
`last_trade_date` is left blank (the default), the resulting contract object has no
`lastTradeDateOrContractMonth`, so IB treats it as an unknown instrument and rejects
the request.【F:src/ib/orders.py†L97-L118】

To fix the warning, set the `last_trade_date` field (for example,
`"20241220"` for the December 2024 MNQ contract) when you create the
`FutureOrderRequest`, or otherwise ensure that the builder receives a valid expiry
code. The canonical IB contract signature uses `Future('ES', '20180921',
'CME')`, and the same pattern applies to all futures symbols.
