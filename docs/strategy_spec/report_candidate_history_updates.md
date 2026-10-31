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
Event content hashes keep the existing economic identity unchanged. Definition hashes describe the
saved screener configuration, not a disposable scan snapshot. The strategy
bundle, execution inputs, origin, as-of timestamps, selector, leases, and active
result CAS remain unchanged. Unavailable-date insertion never overwrites an
existing result. A new observed-revision performance mode requires a separate
explicit product decision; this fix does not introduce one.

Missing optional enrichment is informational and cannot turn a valid candidate
replay or its PnL into incomplete data. Read-only normalization requires an explicit
candidate archiveVersion or the existing candidate-only scanPlanHash contract plus
matching frozen snapshot, date, and selection policy in the active result job.
Ambiguous legacy coverage retains unknown eligibility. No input version, economic
hash, job reuse key, or stored PnL is changed for presentation. Actual missing scans,
partial scan evidence, market bars, instrument economics and missing historical
candidate records remain real failures; no synthetic zero-PnL results are added.

Verification is synthetic/offline. Production candidate revision history and
post-deployment UI/network behavior require separate read-only verification.

Full snapshot fan-out keeps the gateway authentication/browser-session guard and
requires the same strategy_spec license and reports entitlement as GET before
**each** DTO send. Long-lived socket request caches are not authorization proof;
a fresh connection-local check observes revocation and fails closed on errors.
Report ownership remains the existing shared local scope, with no account gate.
