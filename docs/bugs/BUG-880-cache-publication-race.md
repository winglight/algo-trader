# BUG-880 follow-up: normal cache publication misreported as account change

## Evidence and reproduction

The original option/stock flat-boundary failure has a separate fix. A fresh
read-only Audit scan on 2026-11-18 found 13 strategy-position HTTP failures
since 01:45 UTC, with the latest at `01:58:20.480331Z` returning 503 and
`{"code":"ACCOUNT_SCOPE_CHANGED"}` without a reason. Event:
`142e43b2-315a-4176-914b-50122ea1ab7f`; correlation:
`1d1f3029a61f40ceb1944aded9833f3b`.

`DailyMetricsCache._read_snapshot` captured the current immutable snapshot,
awaited a second binding check, and rejected any replacement snapshot by
object identity. A background event refresh between those checks therefore
caused a false account-change error even when binding, account and day stayed
identical. The emitted reason-free error matches the observed failure shape;
without that request's cache snapshot, this does not prove that all 13 events
have this cause.

Three executable regressions fail on original main: ledger, daily metrics and
the actual strategy-position HTTP route. An independent test worker applies
a synthetic fee correction and publishes a new cache during the binding
check. The original HTTP response is the same 503 ACCOUNT_SCOPE_CHANGED.

## Change and validation

After verifying binding metadata again, use the newest published snapshot
when its binding, market-day bounds and actual ledger account scope agree
with the captured snapshot. Reject missing/invalidated snapshots, different
binding revisions, different actual accounts, missing account proof and day
rollovers. No await occurs between selecting that checked snapshot and
returning it. Existing outer account checks, native quantity reconciliation
and flat-boundary checks remain unchanged. No request replays fills or starts
a cache refresh; the refresh in the regression belongs to the test worker.

The final related suite passes 191 tests, including the three repaired paths,
eight explicit binding/account/invalidation/day-change controls, existing
scope and account tests, and strategy owner/exit isolation. Ruff on changed
Python files and whitespace checks pass. No production state, service or
trading configuration was changed.

Retest after normal release: normal event publication must not produce an
account-switch rejection, while real scope changes must remain unavailable.
The earlier `STRATEGY_POSITIONS_BROKER_UNAVAILABLE` incident remains separate:
its original 01:23 Runner logs were unavailable after the already-existing
container recreation at 01:26. Do not claim that dependency failure fixed or
close the task using only local regression results.
