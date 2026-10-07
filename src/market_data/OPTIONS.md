# Local option market reads

`POST /internal/options/v1/snapshots` accepts the shared `OptionMarketQuery` from
authenticated Options, Risk or Orders services. It requires the full account,
profile and generation plus exact economic legs and frozen broker bindings.
The Market service uses its dedicated `market` credential and the existing
Runner resolver/connection; it does not open another broker connection.

Each read checks current capabilities, requalifies the exact contracts, selects
the requested realtime feed (or the sole advertised realtime feed), reads the
native snapshot and rechecks context. The result preserves exact prices,
quote timestamps, missing contracts and quality reasons. Executable evidence
requires the appropriate certified quote capability and existing C04 quality
checks. Cloud research quotes and the old symbol quote cache are not inputs.

Configure `ATI_OPTIONS_SERVICE_TOKENS` consistently with the existing services.
Without a Market credential the new path is unavailable; existing stock routes
retain their behavior. Broker certification remains in the original B01/B02
work packages; implemented data ports never confer trading approval.


The same authenticated service now exposes these typed POST ports:

| Path below `/internal/options/v1` | Existing Broker SDK request |
| --- | --- |
| `/capabilities` | `OptionScope` |
| `/contracts/query` | `OptionContractQuery` |
| `/contracts/resolve` | `QualificationRequest` |
| `/history` | `OptionHistoryRequest` |
| `/quotes/subscriptions` | `QuoteSubscription` |
| `/quotes/subscriptions/{id}/heartbeat` | `OptionQuoteLeaseControl` |
| `/quotes/subscriptions/{id}/stop` | `OptionQuoteLeaseControl` |

These ports accept `OptionMarketRead {context, payload}`. The complete execution
target must exactly match the typed payload's scope. Resolve qualifies economic
contract keys on the selected broker; provider IDs from another research source
are not substituted for economic identity. Returned SDK bindings are retained
for subsequent pages/subscriptions. Snapshot/calendar evidence keeps its existing
frozen-business-binding verification and is unchanged.

`OptionMarketClient` supplies `capabilities`, `contracts`, `resolve`, `history`
and `stream_quotes`; the latter receives the caller's existing pub/sub transport
and reuses Runner's sequence validation, automatic heartbeat and explicit stop.
Market forwards lease controls without creating its own subscription registry or
renewal worker. Caller disconnect/close therefore releases the actual Runner
lease. History pages preserve native cursors and partial coverage. The default
realtime feed selector excludes `provider_native` historical data.

The original full Guardian/Orders/Account walkthrough now performs its existing
catalog, resolution, history and streaming steps through these Market routes.
External native data and certification remain explicit synthetic fixtures.
