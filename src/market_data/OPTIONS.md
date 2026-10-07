# Local option snapshots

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
retain their behavior. Resolve, subscription/history and broker certification
remain in the original M01/B01/B02 work packages.
