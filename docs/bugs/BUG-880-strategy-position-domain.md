# BUG-880: ordinary strategy positions replayed native option holdings

## Evidence

Read-only observations on 2026-11-18 UTC, before this change:

- At 00:22:34, the running Orders service returned HTTP 503 with
  `strategy_position_flat_boundary_unavailable` for
  `/orders/strategy-positions?symbol=QQQ`.
- The same service's `/orders/performance/v2/ledger` returned 200, revision
  `42ecd479e3eceee5fa3f57520241ca6398115c2393eef5f84be8bd46a2985caf`.
  Its 51 QQQ events included order 1634, execution
  `0000dc8f.6c13532a.01.01`, SELL 40 at `2026-11-17T15:35:20Z`,
  contract `conid:320227571`, owner `spec-deployment:43`.
- At 00:23:48, the exact Broker Runner endpoint used by this route,
  `/broker/account/positions`, returned these QQQ positions in order for
  the same account (SHA-256 prefix `917f63bd059c`):

  | Security type | Contract ID | Quantity |
  | --- | --- | --- |
  | OPT | 942271691 | +1 |
  | STK | 320227571 | -40 |
  | OPT | 941722987 | +1 |
  | OPT | 942274051 | +1 |
  | OPT | 942261406 | +1 |
  | OPT | 942266844 | +1 |
  | OPT | 941723002 | -1 |

- The Orders container's SDK `common/accounting/performance.py` SHA-256 was
  `e8249a8d095f17ea4e085c48add6c4b65964cacdaa10150018a8f7595999fe6b`,
  identical to the locally reviewed SDK source. This identifies the file
  observed at investigation time, not the historical process's imported revision.

The observations were sequential, not an atomic database/broker snapshot.
The current stock fill was present in the cached read model. The first native
position was an option with the same underlying symbol; the ordinary ledger
does not contain that options contract. The route filtered only symbol and
account and attempted to find its flat boundary before processing the stock.
The public account-position connector's stock-only view did not expose this
mixed native response. Historical HTTP failure counts may include other causes.

## Change

Exclude explicit option security types (`OPT`, `FOP`, `OPTION`,
`FUTURE_OPTION`) from the ordinary strategy-lot route, using the same type
set as ordinary order-history exclusion. Do not modify native holdings,
execution accounting, cache freshness, or the options ledger. Futures still
participate. Unknown types and `BAG` contracts retain strict replay because a
combo's product domain cannot be inferred from that type alone. Missing
ordinary execution boundaries still produce the original 503.

## Validation and handoff

- With the new fixtures corrected to use the SDK's canonical execution schema,
  the original route fails nine option-domain cases and passes seven controls.
- After the change, 71 Orders tests pass, covering mixed holdings in either
  order, long/short options, option-only holdings, futures, account/symbol scope,
  missing boundaries, broker failure, cache, attribution, and option performance.
- Nine SDK projection/client tests pass. Ruff on both changed Python files and
  `git diff --check` pass. The combined cross-repository pytest invocation first
  failed collection due to the SDK tests' sibling import; running the SDK suite
  from its own repository with its tests directory on PYTHONPATH passes.

These are local regression results and read-only pre-change production
observations. This change has not been deployed or verified in the running
service. After the normal deployment process, retest the native mixed holding
response and the ordinary route at the same observation time: ordinary lots
must retain owner/quantity, options must stay in their domain, and missing
ordinary facts must remain unavailable. Keep BUG-880 in retest until that
acceptance evidence exists; do not mark it ended based on offline tests alone.
