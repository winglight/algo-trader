# Combination candidate history and push updates (BUG499)

A calculation is one `POST /spec/reports/v2/combinations/{id}/calculate`.
Its accepted response contains the operation receipt and a `combination` snapshot.
The existing `strategy_spec.reports` topic carries `reportType: combination`,
`reportId`, and the committed `combination` snapshot. Consumers merge by the
monotonic combination `revision`, not by arrival order, and do not GET the list
for each day-completion event. Initial navigation and reconnect may read once.

Candidate discovery explicitly requests `includeAllRevisions=true` only to
show every actual historical candidate date. Execution remains pinned to the
combination's frozen screener definition. A date containing candidates only for
a different definition is visible as `WAITING_DATA` with
`REPORT_SCREENER_REVISION_CHANGED`; it is not included in economic samples.
Each returned matching event includes its actual `sourceRevisionId` and
`sourceDefinitionHash` inside its content hash. Definition hashes describe the
saved screener configuration, not a disposable scan snapshot. The strategy
bundle, execution inputs, origin, as-of timestamps, selector, leases, and active
result CAS remain unchanged. Unavailable-date insertion never overwrites an
existing result. A new observed-revision performance mode requires a separate
explicit product decision; this fix does not introduce one.

Missing optional enrichment is informational and cannot turn a valid candidate
replay or its PnL into incomplete data. Old persisted candidate coverage is
normalized on read without rewriting economic results. Actual missing scans,
partial scan evidence, market bars, instrument economics and missing historical
candidate records remain real failures; no synthetic zero-PnL results are added.

Verification is synthetic/offline. Production candidate revision history and
post-deployment UI/network behavior require separate read-only verification.
