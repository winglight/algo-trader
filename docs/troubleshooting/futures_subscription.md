# Futures subscription returns empty snapshots

When `/market/subscription` shows an entry such as `MNQ|FUT|SMART|USD|MNQ` but the
`/market/bar/latest`, `/market/ticker/latest`, or `/market/dom/latest` endpoints keep
responding with `404` errors ("No … data available for symbol"), the market data
service was able to register the subscription but never cached any snapshots.

The `MarketDataService` keeps active subscriptions in memory via
`list_active()`【F:src/market_data/service.py†L408-L411】. However, snapshots are only
recorded when the upstream Interactive Brokers (IB) client successfully returns
historical bars or live updates. During bootstrap the service tries to load
historical bars through `IBAsyncClient.get_historical_data()`; if that call fails the
exception is logged, an empty history is stored, and `_latest_bar` remains unset, so
subsequent `GET /market/bar/latest` calls raise the 404 error shown above.【F:src/market_data/service.py†L431-L465】【F:src/market_data/routes/subscription.py†L248-L264】
The same pattern is used for DOM and ticker updates: `_run_dom_stream()` and
`_run_price_stream()` catch any IB errors, log them, and retry without populating the
cache, so the latest endpoints still return `404`.【F:src/market_data/service.py†L96-L171】【F:src/market_data/service.py†L542-L559】【F:src/market_data/routes/subscription.py†L267-L363】

For futures contracts the default configuration expects exchange `GLOBEX`; this is
encoded in `MarketDataServiceSettings.default_future_exchange`.【F:src/market_data/config.py†L85-L109】
When a request overrides the exchange with `SMART`, `_default_contract_factory()`
passes that directly to IB, which rejects the historical and streaming requests for a
futures contract, triggering the failure paths described above.【F:src/market_data/service.py†L875-L915】
Removing the override (so the default `GLOBEX` exchange is used) or supplying the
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
'GLOBEX')`, and the same pattern applies to all futures symbols.
