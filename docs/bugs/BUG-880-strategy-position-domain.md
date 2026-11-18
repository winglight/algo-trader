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

While preparing this branch, main advanced to
`beb56c2759fb0e1a90a84f09b09d3e3238d2da0e` with the same root-cause fix.
Retain that implementation and its existing SDK classifier
`requires_contract_accounting`: `OPT`, `FOP`, `BAG`, `OPTION`, `OPTIONS`,
`US_OPTION` require a separate contract-level ownership projection.
Remove this branch's duplicate inline filtering after integrating main.
This follow-up contributes independent regression controls and incident evidence.
Native holdings, execution accounting, cache freshness, and the options ledger
are untouched. Futures still participate. Unrecognized types retain strict
replay, and missing ordinary execution boundaries still produce the original 503.

## Validation and handoff

- With the new fixtures corrected to use the SDK's canonical execution schema,
  the original route fails nine option-domain cases and passes seven controls.
- Before integrating the overlapping main change, 71 Orders tests pass, covering mixed holdings in either
  order, long/short options, option-only holdings, futures, account/symbol scope,
  missing boundaries, broker failure, cache, attribution, and option performance.
- Nine SDK projection/client tests pass. Ruff on both changed Python files and
  `git diff --check` pass. The combined cross-repository pytest invocation first
  failed collection due to the SDK tests' sibling import; running the SDK suite
  from its own repository with its tests directory on PYTHONPATH passes.
- After integrating main and retaining only its classifier-based implementation,
  119 Orders/risk tests pass, including the new main asset-boundary tests and
  independent strategy ownership/exit isolation. Final diff against main adds
  only this evidence document and the additional route regression tests.

At that handoff these were local regression results and read-only pre-change
production observations, without running-service acceptance. After the normal deployment process, retest the native mixed holding
response and the ordinary route at the same observation time: ordinary lots
must retain owner/quantity, options must stay in their domain, and missing
ordinary facts must remain unavailable. Keep BUG-880 in retest until that
acceptance evidence exists; do not mark it ended based on offline tests alone.

## Runtime acceptance, 2026-11-18 UTC

The separately authorized order-1634 repair deployed through Git fetch,
`repository_update.py` fast-forward and the tracked `update_source_runtime.py`
capture/update workflow. No container source edits or financial ledger repair
were used. Main retains the same fixes; the exact deployed branch ends at
`8aedef784aa0290021bfeb69d45cb41a66956bcc`, preserving the existing adapter/SDK.

- At 00:36:51 the ordinary strategy-position route returned 200 with owner
  `spec-deployment:43`, QQQ SHORT 40, entry link 1634 and no accounting issues.
  Risk restored verified ownership, SL 657.45 and TP 651.45.
- Risk's synchronous UI summary publication was separated from source-price
  evaluation. Regression coverage preserves every price, including a short TP
  crossing followed by rebound while the summary publisher is blocked.
- Late SPEC registration now notifies quote-subscription restoration as well as
  session review. Risk's QQQ latest-price ownership was observed at 00:55:36,
  with fresh pushes at 00:56:11.
- A related domain leak in protective-stop discovery mixed 318 pending options
  journal rows into the ordinary query, causing `native_protection_snapshot_incomplete`.
  The existing `exclude_options` server filter yields zero active ordinary
  orders. Discovery now uses that filter and retains its incomplete ordinary
  snapshot and native cancellation-confirmation guards.
- The final combined local suite passed 144 tests. Formal deployments reported
  verified success and retained trading configuration and storage.

At 01:00:20 Risk generated the real hard-stop exit decision at price 667.5,
above the short's SL 657.45. At 01:00:21 native execution rejected submission
with `market_closed`, returning next open `2026-11-18T09:00:00Z`. The final
observation still has SHORT 40 and no closing submission/fill. This verifies
ownership, price restoration and decision recovery; it does not establish an
actual exit fill. Separate no-overnight calendar/source and intermittent account
scope diagnostics are not claimed resolved by this repair.
