# Local combination report refresh

## Execution boundary

SPEC owns durable report jobs and immutable daily results. Screeners owns the
append-only scan archive. Shared SDK owns the causal selector and the same
historical replay loop, economic accounting and vector workflow adapters used by
Cloud. No report job creates an order, deployment, research session or broker
subscription. Only frozen JSON enters the CPU runner, through `asyncio.to_thread`.

The supported capability is evaluated per frozen strategy bundle. The initial
subset is deterministic single-asset, single-timeframe Strategy V3 workflows for
USD cash equities, with supported Risk/EE/fill/fee policies and `flattenAtEnd=true`.
Stateful, multi-asset, unsupported instrument/universe and explicitly requested
but unattested price-view requirements fail closed. Missing shared runtime or
history provider also leaves `autoUpdateAvailable=false`.

## Frozen inputs and results

- Published bundle, execution defaults, Screener definition, selector version and
  snapshot hash freeze when the combination is created
- Versioned XNYS calendar includes holidays, half-days and daylight-saving time
- Every twenty minutes, selection requires three distinct logical scan
  appearances and admits at most three independent instances per day
- Scan evidence distinguishes complete empty results from partial/failed/missing
  scans. Source observation time, original snapshot identity, expiry, plan and
  complete revision hashes remain immutable; cached receipt time is not freshness
- Instrument tick size and identity come from matching existing contract-detail
  evidence frozen into the scan archive, never a guessed price grid
- Each instance scores from its selected time to the actual cash-session close.
  Earlier bars warm indicators only. Warmup preserves the provider's entire
  returned causal context, including extended hours, while proving required RTH
  slots. It cannot contribute trades, fees or PnL
- Cached history requires explicit valid interval boundaries and complete score
  coverage. Provider-null closure flags are accepted only with elapsed explicit
  interval evidence after close plus five minutes. Explicit `false` remains
  unavailable. History requests disable backfill
- The existing history API does not attest split/dividend adjustment. For bundles
  with no explicit view requirement, the result says `priceView=provider-unspecified`.
  This does not establish raw or Cloud-adjusted-price equivalence
- Net PnL, gross realized PnL and fees come from verified engine facts. Trade count
  counts fully closed entry groups; partial-close slices are not additional
  rounds. Unknown values stay null; proven zero-selection days are zero.
  Win rate, profit factor and Sharpe remain unavailable in this endpoint

## Scheduling, transactions and revisions

One scheduler and two bounded workers run in the SPEC application. Scheduling
starts only after real close plus five minutes. Lease renewal, cooperative stop,
retry backoff and desired-head generations fence stale/superseded workers.
Result insertion, day activation and combination revision advancement commit
atomically. Published state-change notifications occur after commit; notification
failure does not roll back persisted facts.

Pausing auto update blocks future automatic submissions. Already submitted queued
or running work can finish or continue under its exact valid lease. Disabling is
always allowed even if the current strategy capability has become unavailable.

Existing durable heads avoid downloading all historical inputs each minute.
Known engine changes trigger re-preparation. Unannounced historical source
corrections are not discovered automatically. The report's explicit single-day
"重新检查输入" action rechecks a known corrected/failed day:

`POST /spec/reports/v2/combinations/{comboId}/days/{YYYY-MM-DD}/replan`

Body: `{"expectedRevision": 12, "requestId": "unique-client-request-id"}`.
The existing date and revision are checked transactionally; a fresh conflict
returns 409 without enqueueing. The request key is idempotent per combination,
and a same-key/same-date retry returns its original submission before fetching
inputs, regardless of later data/engine changes. A different date conflicts.
Response fields are `jobId`, `state`, `reused`, `comboId`, `sessionDate`. The job is
the original request receipt and can later be superseded by a prepared generation;
clients refresh the combination/day to display current progress.

## Storage and verification

Schema sources are `data/algo_trader.sql` plus the two 20261017 migrations for scan
archives and report jobs. No production migration is performed by this change's
offline verification. Screeners archive history starts when capture is installed;
pre-existing unarchived days stay unavailable rather than being reconstructed
from current scanner membership.

Tests cover the real `StrategyPackageBundle` through SPEC model conversion into
the shared Workflow/Risk/EE engine, causal scans, final bar and warmup gaps,
calendar boundaries, actual fees, independent rounds, immutable results,
generation/lease fencing, pause, idempotent replan, notifications and shutdown.
Repository transaction tests use SQLite with a serialized lock adapter; separate
probes exercise the real SDK session commit/rollback wrapper. They do not replace
a MariaDB integration test of production row locks or DDL.


## One-time initial history (independent of auto update)

A newly saved combination can explicitly submit an initial inclusive date range:

`POST /spec/reports/v2/combinations/{comboId}/backfill`

Body: `{"startDate":"2026-10-12","endDate":"2026-10-16","expectedRevision":1,"requestId":"unique-client-request-id"}`.
The range is required and bounded to 366 calendar days. XNYS sessions in America/New_York
are selected with the versioned calendar; each session must have closed at least five
minutes ago. A range containing no trading sessions is rejected, never marked complete.
Before freezing the one-time history origin, the API reads each exact frozen Screener
archive and runs the shared causal selector. Reads run in batches of at most four;
a failed batch is fully awaited before returning its earliest failing session. Missing
or incomplete archives reject the request with its date/code before any job or
`history_start` write. No historical membership is reconstructed. Existing accepted
same-range retries still return their durable jobs without rechecking inputs.

After successful admission the API returns 202 and real durable `jobs` entries
(`jobId`, `sessionDate`, `state`, `reason`). Archive revalidation and price preparation run asynchronously
through the existing shared SDK worker. Missing historical archives remain visible as
`WAITING_DATA` with a machine-readable reason; current screener membership is never used
as replacement historical evidence.

The first submission atomically freezes `history_start` to the requested start date and
inserts every day/head/job in the same transaction. It requires no existing target days
or jobs and a matching combination revision. `auto_update` is neither required nor changed.
The existing frozen bundle/version/execution and Screener definition remain unchanged.
Earlier history is indicator/state warmup only; scoring still begins at the causal selection
instant and ends at the exchange close. Same-range retries return current desired jobs,
including a prepared continuation, without requiring the engine/calendar to be available.
A different initial range, or an already initialized automatic history, is rejected rather
than silently changing the state source origin. Per-day replan remains available afterward.
The list/detail day objects expose `jobId`, day state and failure reason for durable progress.
The separate auto-update switch still controls subsequent scheduler submissions.

Offline verification uses the actual shared SDK plus transactional SQLite adaptation.
A deployment and live historical-archive availability check remain separate from code tests.


## Archive capture recovery

A temporary failure to persist the frozen session scan plan is retried in the
same session with a 1/2/4/8/16/30-second capped backoff. The exact original plan
object, hash, day key and full schedule remain unchanged; an uncertain commit
is safe under the existing immutable insert/read-back contract. Successful
persistence enables only subsequent scan processing. Earlier missing scans are
not synthesized or replayed, so a recovered session can still be ineligible for
a complete historical Report. The retry ends at the session boundary and does
not alter live broker subscriptions, strategy parameters or order execution.

Whole scan revision writes also retry within the running session. Each revision
is sealed once before enqueueing, preserving its membership, fields, source and
availability timestamps, and event hash. A serialized FIFO keeps earlier causal
revisions ahead of later enrichment; exact uncertain-commit retries reuse the
repository's event-hash deduplication. Explicit pending-write deadlines recover completed or empty scans
even when no new discovery/enrichment arrives. Failed-discovery evidence uses the
same path. Storage retries use a separate capped 1/2/4/8/16/30-second backoff;
permanent evidence-validation failures remain visible and do not block later
valid events. Draining uses a one-second cooperative cancellation budget and never waits behind
another in-flight drain. Work is bounded to 16 writes per drain and 1,024 queued revisions;
overflow is reported as an archive failure rather than replacing older evidence.
This is an in-process session buffer, not durable recovery across a crash or
session close. Lost or never-observed evidence remains a gap. It does not provide
historical reconstruction/import and does not repair already missing day plans.
