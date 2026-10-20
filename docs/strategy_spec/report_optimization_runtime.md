# Report optimization implementation status

The local Report page has three independent modules: canonical account facts,
frozen Screener × strategy replay, and strategy optimization evidence/tasks.
No legacy report data is read, migrated, repaired or deleted by this feature.

## Combination calculation

`POST /spec/reports/v2/combinations/{id}/calculate` takes only
`expectedRevision` and `requestId`. Screeners owns the immutable archives and
exposes cursor-paginated `report-scan-days` for the exact frozen definition hash.
SPEC checks the closed exchange session and the shared causal selector for each
discovered date before queue admission. Incomplete days are returned in `skipped`;
they never become zero-PnL days. Transport/auth/schema failures remain errors.

One transaction locks the combination, checks its revision, preserves its history
origin, reuses unchanged generations, creates new/repaired jobs and records the
request receipt. Manual calculation works with automatic updates disabled.
Workers retain the existing shared SDK replay kernel, provenance, leases and
atomic result publication. Missing archives/invalid scans no longer retry forever.
The automatic scheduler does not invent target dates without archived evidence.
Existing failed rows remain inspectable, but scan-evidence exclusions are not
included in the count of calculable target days. There is no historical scan
reconstruction and no current-candidate fallback.

The former backfill/replan HTTP contracts are retained for existing clients; the
desktop page uses the single calculate command and offers no range inputs or
per-day buttons.

## Optimization application and MCP

New tables `report_optimization_entities` and `report_optimization_commands`
persist preview/task aggregates, immutable command receipts, CAS revisions,
evidence, plans, native requests/results and local dispositions. Assessment uses
Orders' canonical ledger with the exact same reporting policy as account/cards/
PnL. Decimal facts remain strings. Immutable version references/content hashes and effective deployment overrides
are frozen separately; the latest published version never substitutes for a
historical deployed version. Existing imported bundles remain in the version repository. New candidate handoffs,
forward facts and command receipts use its configured encryption policy as well.

The HTTP adapter and stateless Streamable HTTP MCP adapter call the same service:

- `GET /spec/reports/v2/optimization`
- `POST /spec/reports/v2/optimization/assessment/preview`
- `GET /spec/reports/v2/optimization/{id}` (optional `reconcile=true`)
- `GET /spec/reports/v2/optimization/{id}/wait?afterRevision=N`
- `POST /spec/reports/v2/optimization/{id}/commands/{command}`
- MCP endpoint: `/spec/reports/v2/mcp`; discover using `tools/list`.

Start with `reports_get_context` and the connected Studio MCP session context, commit the exact
assessment preview, commit an objective/stopping plan, then use
`reports_optimization_studio` with the actual Studio tool schemas. Only current
workspace Campaign/intake/Study commands are admitted. Studio owns its research
contracts, native jobs, data exposure, costs and scientific gates. Explicit local
candidate limits must be carried into a newly created native Campaign. Other
cumulative budgets default to null. No actual research is started by installing
this code or by previewing/committing an assessment.

Native mutation intents are persisted before I/O. A lost reply remains
`NATIVE_PENDING`; restore it and retry the same native envelope/idempotency key.
A different command cannot interleave while the outcome is unknown. Successful
reconciliation appends the exact server result and its hash. A bound Study is an
accessible reference, not proof of matching local-baseline economics or a pass.
`KEEP`, `REJECT`, and `NEEDS_MORE_EVIDENCE` dispositions cannot change deployments.
Stopping local follow-up does not cancel an already admitted native computation.

The local gateway authenticates the current user and applies Reports licensing
and admin write checks. Native Studio requests go to its configured Cloud Gateway
and retain user authorization; no Screener shared secret is introduced. Study/candidate handoff reads use the existing current-user Gateway session and
current workspace controller, without a separate key, public interface or scope
elevation. Agent research uses its already connected Studio MCP. The optional
Report-to-Studio MCP proxy requires resource-scoped OAuth. An MCP host may provide
its delegated current-user access token in `X-ATI-Studio-Authorization`; it is
forwarded only to the configured Studio MCP origin and is never persisted. A
normal Cloud browser session that lacks MCP scopes is not silently elevated.
Expired/missing authorization is an explicit connection error. Optional proxy credentials are not a prerequisite for the local closed lifecycle.

## Closed optimization loop

The desktop page and `/spec/reports/v2/mcp` share the same versioned commands.
`tools/list` is the source of input schemas; mutation envelopes require
`expectedRevision` and `requestId`. Discover allowed actions with
`reports_get_optimization`, and wait without an open browser through
`reports_wait_optimization`. No client-supplied metrics or pass flags are accepted.

1. `reports_get_strategy_contract` reads the actual deployment graph and effective
   Risk/EE, including its runtime overlay, version and CAS. The shared SDK registry
   projects that effective runtime for *new* native Study intake. It does not
   rewrite stored strategies or old reports. Unknown semantics fail explicitly.
2. Complete native Study health, full EE/development comparison, frozen independent
   checks and simulation qualification through the native command adapter. Cloud's
   new read-only `research_study_export_candidate` returns the owned frozen
   candidate, baseline, compiled SPEC, contracts and native qualification receipt.
   It neither publishes a Workflow nor authorizes deployment. Wall-clock compiler
   metadata cannot change the immutable export hash.
3. `reports_optimization_adopt_candidate` freezes that export against the assessed
   deployment revision. `STUDY_C0` proves the effective original matches the native
   C0. `FROZEN_DEPLOYMENT` supports separately researched parameter/structural
   candidates: Report B is the actual frozen deployment, while the candidate
   Study's own C0 remains separately referenced. Candidate C still requires native
   qualification. Neither name equality nor a bound Study alone is sufficient.
4. `reports_optimization_compare` durably queues full B/C replay. Both receive the
   same immutable bars, source origin, session calendar, fee snapshot, quantity,
   account limits, fill/slippage policy and SDK digest. The assessment also freezes its actual as-of time, so a current month does
   not require future bars. Every already completed session must be present;
   an in-progress session is disclosed as excluded and never scored as a
   completed day. Intraday A facts are not compared against full-day B facts. A−B is
   only a diagnostic gap when the account scope is compatible; C−B is the candidate
   increment. The frozen plan's economic tolerance gates forward admission.
   Descriptive differences do not assert statistical significance.
5. `reports_optimization_start_forward` freezes explicit session/trade/PnL/drawdown
   thresholds before new observations. It starts at the next complete cash
   session. A dedicated Market Data owner and Redis subscription receive newly
   closed bars; there is no Orders/Trading deployment and no broker order call.
   Provider snapshots alone and historical downloads cannot become scored forward
   observations. Only pre-session warmup may come from the historical provider.
6. Each accepted live bar is durably journalled with its observation time and
   immutable content hash before economics. Duplicate delivery is idempotent;
   conflicting revisions, missing intervals, stale/open/future bars, changed
   adapter binding and engine changes cannot produce a pass. Recovery replays the
   complete journal from its fixed feature origin using the shared kernel. It
   does not truncate recursive warmup or force-liquidate at every prefix end.
   Full-session close preserves the existing historical economics contract.
   Cash carries between completed forward sessions. The gate uses complete
   sessions, actual new-feed trades and continuous mark-to-market drawdown.
7. `stop_forward` retains all evidence. `restart_forward` retains the failed/stopped
   attempt and starts another future cohort with the *same* preregistered gate;
   journals are namespaced by attempt. Stream ownership is released on completion
   or stop. Historical simulation remains historical evidence.
8. `preview_apply` freezes the exact current revision, target, quantity/Risk/EE
   difference, expiry and application identity. `apply_configuration` requires
   explicit authorization text plus that preview hash. A durable worker waits for
   every old position and pending order to finish. Existing trades continue using
   the old runtime until that safe boundary; they are never rebound to new exits.
   The deployment run lock, all order/position guards, optimistic DB CAS and unique
   persisted application marker prevent overlapping writes. A prepared cutover
   cannot lose its recovery intent to a concurrent cancel. Unknown/truncated
   ownership fails closed. Definite foreign configuration conflicts remain visible.
9. Native candidate imports use a deterministic private version label and the
   existing import validator/encryption policy. Lost acknowledgements reconcile
   that exact DB revision/marker and restore Risk registration before completing
   the local receipt. Application records distinguish configuration save, runtime
   acknowledgement, and the first canonical new entry fill. Rollback uses the
   same preview/authorization/flat-boundary path and creates a new application;
   it does not erase candidate evidence or historical effects.
10. Effects use the Orders-owned canonical ledger filtered by deployment and the
    applied version/cohort. Their date origin is the first actual entry fill,
    rather than a button click or the old account balance. Configuration drift
    stops publication of mixed cohorts. Strategy TWR stays null without a real
    capital allocation. At activation plus the plan's calendar months, the next
    exchange session creates an immutable ReviewRun and a separate assessment
    task with exact parent/application/ledger references. `refresh_effect`,
    `review_effect` and `review_decision` support Agent follow-up without UI clicks.
    KEEP/RESEARCH/ROLLBACK dispositions preserve their rationale; research proceeds
    in the new assessment, and rollback still requires its explicit apply command.

The backend starts and closes the deterministic worker with the SPEC service.
HTTP/MCP disconnect and Agent absence do not cancel admitted local computation,
forward observation or due-review creation. Native AI research itself remains
Studio/Agent-owned; credentials are request-scoped and never written into tasks.
Task/fact documents and command receipts follow the existing configured bundle
storage encryption policy. Task lists expose summaries; full strategy definitions,
source rows and execution facts load only when details are requested.

## Capability and verification boundary

Cloud and Report advertise `forwardPaperAvailable=true` as an implemented local
Report runtime capability. Runner/feed readiness is separately checked per
session. The legacy historical Campaign qualifier cannot certify forward results;
its response directs the caller to the new-feed receipt flow. No UI LIVE/PAPER
split is reintroduced.

The supported shared prepared-runtime matrix currently covers deterministic,
single equity/ETF USD, intraday RTH, registered fees, next-bar-open simulation,
fixed quantity, no pyramiding and daily flat positions. Unsupported instruments,
stateful execution feedback, custom fills, unprojectable rules and model contexts
are explicit capability failures. This is a new-market *simulated* execution
ledger under a frozen fill model, not a claim of broker fills or market latency
certification. Account performance continues to use actual Orders fills.

Engineering verification uses synthetic isolated data, real SDK graphs and both
local/Cloud consumer paths. It starts no paid research, live forward session,
broker order, production deployment, migration, backfill or old-data cleanup.
The installed SDK source digest is frozen and checked at execution. Source and
test success do not establish that already running services have been redeployed
with the same digest; deployment readiness must be checked after release.
