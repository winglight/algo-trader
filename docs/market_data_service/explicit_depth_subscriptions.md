# Explicit market-depth subscriptions (BUG344)

The ordinary dashboard subscribes to `market.price.latest`, `market.bar` and
`market.indicators`. The indicator channel is shared output, not a declaration
that its reader needs every producer. EMA/RSI need bars; only an explicit
`market.dom` or `market.depth` topic requests order-book depth / DOM CVD.
Top-of-book ticker and latest-price streams must not imply depth.

WebSocket stream intent is computed from each client's current topics. A shared
record's aggregate flags are a view of all owners, never a new owner's request.
Partial unsubscribe removes only that owner's no-longer-required streams.
Non-bar requests use the symbol key; bar requests use `SYMBOL|bar_timeframe`.
Other clients and other timeframes with the same owner retain their references.
Lease refresh/reconnect must reconstruct the remaining intent without adding
DOM to ordinary charts.

A non-transport source rejection blocks the existing depth request. An ordinary
idempotent upsert or lease refresh is not an actual source change and must not
restart that rejected request. Its explicit owner intent remains available for
real dependency recovery or an explicit restart; the error is not hidden and
DOM is not disabled globally.

## Root cause and verification boundary

Before this fix, the generic indicator topic unconditionally enabled DOM, the
shared coordinator could attach another owner's DOM flag to an ordinary owner,
and removing a DOM topic left it active while any other topic remained. A lease
refresh then re-entered `ensure_dom_stream_started`, which ignored the blocked
stream state and logged the same permanent adapter rejection repeatedly.

The regression suite exercises the default dashboard topics through the real
subscription route and service with offline broker fakes. It verifies no depth
request for ordinary charts, exact owner release, explicit depth preservation,
and no retry until source recovery. It does not claim to identify a current
production WebSocket owner or verify deployment. No production subscriptions,
broker configuration, or orders are changed by these tests.
