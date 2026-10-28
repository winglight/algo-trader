# Option Guardian foundation

`OptionProtectionRepository` owns `option_protection_session` and immutable
`option_protection_command` receipts. Apply `ATI_OPTIONS_V9_PROTECTION` after
the shared exposure schema; the public installer contains the same block.

`OptionGuardian.prepare` is an internal Risk entry point for a server-verified
`ExposureRequest` and frozen `OptionExecutionSpec`. It obtains the actual Orders
writer lease, then commits the existing shared-account HELD reservation,
PREPARED session, request receipt and Risk outbox in one Risk transaction.
It does not expose a balance/plan installation API to callers. A round has one
session; retrying the original command returns the original receipt. An Orders
lease acquired before a failed Risk transaction does not reserve money or send
an order.

Protection controls use the dedicated service credentials:

| Path under `/internal/options/v1/protection-sessions/{id}` | Caller | Behavior |
| --- | --- | --- |
| GET | Options, Orders | Complete scoped session, frozen plan and health reasons |
| POST `/tighten` | Options | CAS; only increases effective signed stop; retained reason/receipt |
| POST `/close-requests` | Options | 202 durable request; one accepted pending intent, all triggers retained |

The shared `OptionProtectionClient` carries full context, exact decimal strings
and stable command IDs without automatic write retries. Controls cannot change
the plan, actual legs, epoch, broker group or permit. A close request is not a
submitted order or evidence of a fill.

The existing Risk application installs the repository and Guardian. Setting
`RISK_OPTIONS_GUARDIAN_ENABLED=true` (or the corresponding injected resource)
starts its independent five-second lease loop. It discovers Orders through the
existing service registry with the explicit Risk credential. The loop reads
persisted active sessions, renews Orders' 15-second writer leases, and stops
before clients/database shutdown. It does not call Options or Studio. Missing
credentials/discovery cannot create writer authority. The switch is off by
default and does not enable an account or certify an adapter.

A replacement process has a new instance ID. Orders prevents takeover while
the previous lease is active and advances epoch after expiry. The replacement
records RECOVERING and retains the prior stop and pending close intent; no new
broker group is created. Neither lease expiry nor process shutdown releases
money or marks a session CLOSED.

## Opening claims and dispatch authority

The internal verified preparation port can now retain a `ProtectionEntryAuthorization`: the exact opening command, original AccountExposureClaim hash and independently collected Market entry snapshot. It also requires the matching independent Account snapshot. Only this form can authorize opening; older PREPARED sessions without these inputs cannot send. Risk retains the original request, account proof and command with HELD/PREPARED/outbox in one transaction.

For these option claims, reservation identity is `reservation-` plus the digest of stable account, OPTIONS and Risk command ID. This lets the final immutable command include its reservation before preparation, without excluding authority fields from the command hash. Legacy reservations retain their existing IDs. Preparation matches exact contract deltas, plan/bindings/groups/TIF, account permissions, certified native shape/tick, entry window, quote/limit and source estimate validity. Production option estimation/fee/calendar policy provisioning remains a separate integration; the internal port is not a caller-supplied financial estimate API.

Orders alone can GET `/internal/options/v1/reservations/{id}`, POST `/{id}/claim` with `{command,expected_version}`, or POST `/authorize-dispatch` with the full retained command. Claim binds the same shared-account reservation to the unique group. Every claim and fresh send approval checks Account against the current budget under its row lock, including halt, context, permissions, freshness and checkpoint, and requires the same live PREPARED Guardian/epoch without a competing exit. Dispatch additionally requires COMMITTED; its proof lasts at most two seconds and no longer than quote/account/lease validity. Committed exposure has no expiry-based release.

The existing integration now sends a real constructed native opening before its partial-fill/protection/normal-close flow. Broker responses and source certification are explicit fixtures. Full exit readiness, residual/cancel/replace and account activation remain incomplete; this does not certify a production trading account.

## Entry evaluation and preparation API

Options alone can POST `/internal/options/v1/evaluations` and `/internal/options/v1/reservations`, using the shared `OptionEntryClient`. Both accept the strict `OptionEntryRequest` (`context`, command/round/group/intent IDs and the frozen `spec`). Risk independently reads Account, current calendar and ENTRY quotes, then calculates fee-aware bounded loss, actual-quantity Greeks and funding needs. Read-only evaluation also checks the current shared budget, outstanding claims and halt; it creates no reservation or protection session. Preparation rereads evidence and atomically creates HELD/PREPARED, the exact opening command and outbox through the existing ledger.

Funding and opening/emergency-closing fee bounds come from an explicit server-side policy provider, injected as `option_entry_policy_provider` or configured with `RISK_OPTIONS_ENTRY_POLICIES` (a JSON list of `OptionEntryPolicyEvidence`). Each policy binds an exact account/plan, source, revision, certification and validity window. Empty configuration blocks entry. Conservative bounds must cover interim assignment funding; expiry payoff alone is insufficient. Missing fees or Greeks are not zero. Production source provisioning and adapter certification remain outstanding.

The retained `risk_evidence` includes original request, Account, calendar, market, policy and computed metrics. Its validity is bounded by all source ages, entry cutoff and the writer lease; the current policy is checked again at claim/send. Command identity uses the original business request, so an identical retry returns the original preparation receipt even after the original quote expires. It cannot replace the command using a newly sampled quote. The existing main flow now calls both real HTTP endpoints before opening and closing; normalized Greeks and session clock are explicit test fixtures because the native Alpaca Greeks source remains incomplete.

## Orders and Account consumption

A separate Guardian input loop invokes the existing bounded Orders journal
collection and the Risk-only `/internal/options/v1/order-groups/protection-snapshot`
query. The snapshot binds session/round/basket/plan to exact financial lots,
parent status, close slot and immutable Orders sequence/checkpoint. Orders checks
the current Runner context and delivery head before returning it. Account's
existing authenticated snapshot API independently refreshes broker observations
and ownership. Slow observation requests do not block the writer heartbeat.

Risk persists the evidence with the protection update and outbox under the
shared account lock. Only the current live owner/epoch can advance it. Actual
legs come from Orders-owned quantities; Account positions never manufacture
fills or reassign another basket's lots. Older financial/group versions cannot
replace newer observations. Missing Account evidence retains the actual Orders
quantities while marking reconciliation required.

The shared reducer uses existing group/residual arithmetic: partial legs remain
residual exposure, matched positions become ARMED, an existing Orders close slot
is retained during EXIT_WORKING, and zero remaining quantities become
FLAT_PENDING_RECONCILE. Unknown orders, source lag, ownership mismatches and
unallocated lifecycle facts remain explicit blockers. Zero positions and parent
terminal states never release money, clear the close slot or create CLOSED.

## Market evaluation

The input loop now reads authenticated Local Market snapshots for the frozen
exact contracts through the existing Runner/adapter connection. It evaluates
the shared signed-value stop, take-profit and trailing policy. Orders supplies
actual opening-fill revisions for entry premium; order limits are not used as
the fill price. Effective stop, highwater, trailing activation, market evidence
and the decision persist in the same protected account transaction.

The independent lease loop also checks the deadline and global halt without
waiting for Market or Account I/O. Triggers preserve a single close intent and
the existing reason priority. Missing or stale prices record `EXIT_BLOCKED_PRICE`;
they do not convert a limit exit into a market order. Residual quantities are
not evaluated as a complete spread. Evaluation records the intent; the input
loop then attempts the normal close admission described below.

## Normal close authorization

For reconciled matched groups, Guardian constructs the actual opposite closing
legs and allocates only unreserved Orders-owned lots. Native shape/tick evidence
comes from Local Market's current Runner capability response. The signed close
limit is `-liquidation_value + max_exit_slippage`, conservatively rounded using
the existing C04 tick rule. An active prior close, unresolved original order,
residual quantity, missing permission or unavailable quote blocks this normal
path and retains the intent.

Risk atomically retains the exact command and `ClosePermit` in the protection
session/outbox. Validity is bounded by ten seconds, the quote, writer lease and
Orders observation. Retries/restarts retain the same command; expiry or unknown
admission does not create a replacement automatically. Orders independently
reads `GET /internal/options/v1/close-intents/{id}/permit` with full context and
`close_permit_id`; only its credential is allowed. Risk rechecks current writer,
expiry and active group. A receipt is not dispatch authority.

The Guardian submits through the real Orders HTTP admission path. Owned-lot
allocation, epoch and close-slot checks remain in the existing Orders transaction.
Normal matched-group permit/admission now feeds the Orders/Runner durable send
boundary. Orders re-reads the current permit for Runner authorization; a stale
permit cannot become a new send. Native adapter completion/certification,
residual liquidation and cancel/replacement remain
subsequent parts of the original R02/O01/B01/B02 work.

Initial preparation records `PROTECTION_INPUTS_REQUIRED`; actual inputs and
evaluation clear their respective required markers. `EXIT_EXECUTION_REQUIRED`
remains for active sessions until the full residual/cancel/replacement path completes R02/O01. A proven CLOSED session clears its active health reasons.
This foundation alone is not an entry readiness proof. The reservation endpoint
and guarded broker writer do not activate a production account. The MariaDB/HTTP flows use
explicit synthetic broker/context/estimate inputs, not Paper/Live certification.

## Terminal closure and release

When observation reaches `FLAT_PENDING_RECONCILE`, the Guardian input loop calls Orders' terminal reconciliation endpoint. Orders independently reads Account, verifies original native terminal events plus actual owned quantities, persists its receipt and releases the close slot. Risk then refreshes Account and Orders itself; it requires current complete evidence, unchanged financial/raw sequences, the same terminal groups, no active close slot and its current Guardian writer.

Risk records the full typed terminal receipt, CLOSED protection state, RELEASED account reservation and both outbox effects under the existing shared budget lock in one transaction. Source reads happen before that lock. Retry after a committed close returns the retained state. Global halt or an expired entry quote does not prevent release of exposure proven closed. A source gap, unknown order or delivery discrepancy prevents closure; missing fees alone do not.

Normal completed rounds now finish the existing main flow. This does not complete never-opened cancellation, residual/cancel/replacement, later-correction recovery, account activation or broker certification.


## Reconciled close replacement

For a terminal canceled/rejected/expired active CLOSE, the Guardian observation loop requests Orders reconciliation, refreshes Account/Orders/market inputs and issues a new exact command and permit for the same exit intent. Quantity is capped by both current matched owned inventory and the old group's reconciled unfilled quantity. Price uses the fresh executable quote, frozen exit slippage and certified net tick. The original `max_attempts` limits native attempts across this intent.

Risk retains the complete replacement receipt and authorization; Orders transfers the single close slot only while accepting that command. The main flow has been debugged through partial close, cancellation, remaining-quantity replacement, CLOSED and reservation release. Residual handling, manual/opening replacement, unsent cancellation, later-correction recovery and production activation remain original pending work.


## Never-opened accepted order cleanup

A flat session whose accepted orders are all terminal now enters FLAT_PENDING_RECONCILE even when it never acquired an owned lot. The normal Guardian loop obtains Orders' terminal receipt, including a typed local NOT_SENT proof when Orders aborted before dispatch, then independently refreshes Account/Orders and closes/releases in the existing shared-budget transaction. A round with no opening execution or lots retains `close_reason=CANCELED_BEFORE_OPEN`.

This path is verified through the existing HTTP/MariaDB main flow. A preparation with no accepted Orders group uses the durable Orders intake fence described below; absence of an order response or expiry alone does not close that session.


## Unaccepted preparation cleanup

When the existing close control requests cancellation before intake, or the retained opening command expires against the Orders database observation time, the Guardian obtains a terminal receipt carrying that exact opening command. Orders proves that the round has no accepted group or execution and atomically fences future intake. Risk independently refreshes Account and Orders, rechecks the exact original authorization and flat quantities, then closes the session and releases the reservation through its existing shared-budget transaction. The closure retains CANCELED_BEFORE_OPEN.

Retries after an intermediate failure reacquire current evidence while the durable Orders fence remains in place. Expiry is only a cleanup trigger: incomplete evidence keeps the session recoverable and never authorizes release. The main flow was debugged for explicit cancellation and automatic expiry, including rejection of a delayed opening and continuation into the normal trading round.


## Residual exit orchestration

The Guardian persists a residual exit intent, cancels remaining working orders through the existing Orders cancellation API, and waits for original terminal facts plus independent Account reconciliation. `FLATTEN` reconciliation keeps the current close slot until successor intake; it also supports the original terminal OPEN as the first predecessor. Its consumed allocation baseline and old-to-new links reuse the existing replacement storage.

The shared selector closes any actual matched groups using the original native combo, then selects remaining single legs with shorts before longs. It never adds a leg or repairs a position through opening orders. Each step obtains a fresh PROTECTION quote, owned-lot allocations, exact permit and the original tick/slippage/attempt-limit checks. The selected market evidence is retained with that authorization, while the frozen execution spec remains unchanged. The Guardian proceeds after each terminal reconciliation until the normal flat closure releases the reservation.

The existing main flow was debugged for a canceled partial opening followed by matched-combo closure and the remaining long sale or short buyback. Broker inputs and capability certification remain explicit fixtures; unknown sends, delivery differences, insufficient quotes or exhausted attempts stay blocked for reconciliation/review. Later financial correction recovery, manual/opening repricing and emergency takeover remain original pending work.


## Manual close price control

Options-only `POST /internal/options/v1/protection-sessions/{session}/replace/{group}` accepts `OptionReplaceRequest` and verifies the group belongs to that protection session before forwarding to Orders. Orders atomically retains the new price and cancellation. The existing Guardian replacement loop waits for original terminal/account reconciliation, selects actual remaining quantity, and applies the retained signed limit only if it satisfies the current executable quote, frozen exit slippage and certified tick. There is no new native replace writer or confirmation step.

This completes normal CLOSE repricing in the existing main flow. Residual liquidation retains its own price policy; OPEN repricing still requires fresh entry assessment and account reservation adjustment.


## Opening replacement and reservation adjustment

Options-only `POST /internal/options/v1/entry-replacements` accepts context, command_id, protection_session_id and previous_group_id. Risk obtains Orders' OPEN_REPLACE terminal receipt, independently refreshes current Account/Orders/protection evaluation, and derives remaining groups, the retained requested limit and attempt count. Caller-supplied replacement terms on ordinary evaluation/preparation are rejected. Current entry window/calendar, native route/tick, original adverse slippage, fees, Greeks and account capacity remain required; an exit intent or residual exposure prevents reopening.

The frozen spec, round and reservation ID remain unchanged. Entry assessment conservatively covers the entire possible position at the greatest original/successor limit, using cumulative fee bounds; contract deltas and the actual successor command contain only the remaining quantity. Under the shared budget lock, Risk excludes the superseded claim from capacity totals, checks the fresh full-round requirement, and atomically stores the new COMMITTED claim, exact group binding, protection authorization and outbox. Apply the PROTECTION SQL block for `option_entry_replacement`, which retains the complete previous reservation and immutable result. Duplicate business commands return the original receipt.

Orders alone transfers the opening slot and performs native dispatch; Risk never sends an opening. Fresh authorization checks current policy, account, financial sequence and Guardian state. The current order's own SENDING marker is expected during its one-time gate, while other unresolved evidence remains blocking. The existing main flow verifies one filled group followed by a one-group replacement at 1.6, reservation adjustment from 320 to 327.8, then normal close/release. Broker responses, certified policies and budget-source installation remain explicit fixtures; production source/activation and Options runtime orchestration continue in their original work packages.


## Late-exposure recovery

The independent Guardian input loop queries Orders' durable recovery notices for protected account contexts, including accounts whose sessions are CLOSED. It obtains a current writer lease and exact Orders facts, then under the shared budget lock restores the original reservation to COMMITTED with its retained cash/BP amounts, sets `option_recovery_required`, and stores RECOVERING, actual quantities and a dedicated close-only recovery intent. The previous reservation and recovery notice are preserved in the transactional outbox. Recording existing exposure does not depend on entry capacity, halt or an expired entry estimate.

The restored amount retains the original funding provision; it is not a new assertion that unexpected or unbounded exposure has been fully estimated. All new coordinated admission remains frozen. Orders activation is requested only after that transaction; an interrupted activation can be retried. Guardian then independently refreshes Account/Orders and continues the existing residual exit path. The first recovery exit is anchored to its recovery notice, so it does not reuse an already consumed historical replacement link.

After current terminal/account reconciliation proves flat, ordinary finalize releases the reservation. It clears the recovery admission flag only when no other recovering Risk session remains active; other halts and restrictions are preserved. Missing native evidence, changed allocation-consumption baselines, delivery differences or unknown sends remain in reconciliation with entry blocked. Apply the updated EXPOSURE SQL block for the persistent flag. The existing HTTP/MariaDB main flow covers late matched opening fills after closure, restored funds, another actual close and final release; broker responses remain fixtures.

## Returning after Orders emergency exit

Before renewing or reclaiming a writer, Guardian reads Orders' authenticated emergency status. ACTIVE operations retain the fence even if their lease expires; Guardian cannot reclaim or issue another close. Once Orders has retained a flat terminal proof and marked CLOSED, Guardian acquires the current next epoch, records RECOVERING, and uses ordinary fresh Orders/Account terminal reconciliation to release the original reservation. Orders never directly releases the Risk ledger. The existing main flow verifies the reservation stays COMMITTED while Risk is unavailable and becomes RELEASED only after this return path.

## Released-close execution corrections

When current Orders evidence reports a changed released-consumption baseline, Guardian persists the existing residual-exit intent, cancels any working successor, and asks Orders for allocation reconciliation after terminal evidence is available. Orders independently reads Account and persists its exact proof. Guardian then refreshes the ordinary Orders/Account inputs and continues actual-quantity liquidation; no correction flag substitutes for a close permit or bypasses max_attempts. A previously closed round still goes through late-exposure reservation restoration before this step. The existing main flow verifies a canceled close's fill bust alongside the late opening fill, followed by proof-backed reconciliation and final release.


## Account admission activation

`RISK_OPTIONS_ACCOUNT_POLICIES` supplies explicit account-scoped limits, an existing-exposure risk bound, source/version/lifetime and cash-estimator certification matching PAPER/LIVE. It defaults to empty. Configured policies bind the authenticated Orders and Runner clients through existing service discovery; the Account client remains independently managed.

Options alone may POST `{context, command_id}` to `/internal/exposure/v1/accounts/activate`. Risk reads Orders' actual configured writer coverage, enforces Runner's durable ordinary-entry fence, refreshes Account after that fence, and reads Orders coverage again. All evidence must be current, scope-matched and complete. No balance, limit, writer flag or certification is accepted in the HTTP request.

The shared account row lock covers initial policy installation, independent Account budget refresh, full admission evidence/hash, ACTIVATE command receipt and outbox. HTTP and broker work precede that lock. Retries return the original receipt; the endpoint cannot replace an active account's policy/context, reset claims, clear halt or clear recovery. Entry checks reject an expired activation policy and require its exact current server allowlist definition at evaluation, reserve, claim and dispatch. Removing the account or changing its policy blocks new risk without changing retained claims or activation receipts. Runner enforcement remains in place if later Account/DB activation fails.

The original cash order flow now starts from disabled admission and uses these real HTTP services to activate, reserve and dispatch once; account/broker values and certification remain explicit synthetic fixtures. This does not enable a real account or replace the existing option protection readiness checks.

## Cash fills reflected in Account funds

Account opening-policy expiry or removal from the current allowlist does not
block independently proved owned cash/delivery reductions. Retained activation
hash, current account/context, writer coverage, quantity allocation, fee bounds
and close capacity remain required; this exception cannot authorize an opening
or an unowned exit. Existing option protection/close permits remain independent
of the opening policy.

Orders may POST `{context, command_id, expected_version, orders_evidence_ref}` to
`/internal/exposure/v1/reservations/{id}/reflect`. Risk independently reads the
retained native terminal order and matching executions from Orders, refreshes a
complete Account snapshot after that native observation, then revalidates the
same Orders facts before entering the account transaction.

The Account snapshot must include independently booked cash executions. Every
Orders fill must match one native Account FILL by its full activity ID or UUID
candidate, native order, qualified asset, side, quantity and price. Alpaca retains
the original activity and order bytes before reading account funds. A newer
snapshot timestamp alone cannot authorize reflection; absent or ambiguous booked
executions leave the reservation COMMITTED. This does not certify native source
completeness or add a broker capability.

Account funds refresh, REFLECTED mutation, complete proof outbox and permanent
command receipt commit together. Duplicate BP/cash deductions become zero while
held position risk remains unchanged, including when entry is halted. No caller
balance or flag authorizes reflection. Missing executions, incomplete Account
evidence or a stale/mismatched checkpoint leave the claim occupied. Actual risk
release after an owned exit still requires its separate flat-position proof.

For `release` with reason `OWNED_CASH_FLAT`, Risk reads the independently owned
execution/allocation proof from Orders and refreshes Account. Every original
buy and terminal sell must match booked native activities. It then re-reads the
same Orders proof and checks that each close has its own admitted reduction and
reflected receipt. Original entry and related zero-risk closing claims release
in one account transaction with the complete proof, Account checkpoint, outbox
and command receipt. Entry halt does not block this reconciliation; incomplete
closing coverage retains the original position risk.

Account settings are read and saved through Options-authenticated
`GET/POST /internal/exposure/v1/accounts/limits`. They share the stable account
lock and permanent `LIMITS` command receipts. Local administrators can set
nonnegative maximum open risk cash and buying-power claim limits independently
of Risk's installed admission policy. Zero blocks corresponding new exposure. The
setting has its own CAS version, actor, timestamp and transactional outbox;
Account refresh preserves it. It cannot activate an account, replace Account
funds or baseline risk, renew certification, clear halt/recovery, or edit frozen
plans. Evaluation, reservation, replacement and opening claim/dispatch use the
saved user limits (or the preexisting policy when no user settings exist). Lowering a limit does not cancel existing
orders or close positions; verified reductions keep their existing path.


### Exit price failures preserve the known protection state

When a retained exit intent encounters `EXIT_BLOCKED_PRICE`, `PRICE_POLICY_EXCEEDED`, or `ZERO_NET_PRICE_UNSUPPORTED`, the Guardian input-failure handler adds the `EXIT_BLOCKED_PRICE` health flag and retains the existing session status, inventory, intent and active close group. A price failure alone does not move known exposure into RECOVERING. Other input failures retain the existing RECOVERING behavior, and writer fencing still applies to every update.

The original executable-price, tick, slippage, permit expiry, attempt and account checks still reject dispatch. A current successful observation/valuation can clear the price flag through the existing reducer; this does not authorize a close until the original close-permit checks pass. The UI distinguishes missing price, an out-of-policy replacement limit, and a route that rejects a zero net price, and never reports a triggered exit as a completed close.


### Model entry assessment

`OptionEntryRequest.model_policy` is an optional frozen companion to the original
SPEC. Model plans pin `algorithm_versions.entry=option-entry-model-1.0.0`;
requests missing the companion policy are rejected. It binds the exact SPEC hash and installed pricing pin, T03 threshold or
T05 profit terms, fixed target, model/pricing versions and one adverse buffer.
Quote-only request/evidence serialization and hashes remain unchanged.

Risk reads current model evidence directly from Market, never from a Local
proposal. It rechecks the exact option snapshot, native underlying feed/time
basis, references, quantities, tick, convergence, target/trigger validity and
fees. T03's underlying trigger and executable crossing must both hold. T05's
frozen round-trip costs must cover independently installed fee bounds. Model
prices remain bounded by the original user cap; funding/risk reserves use the
whole original cap, independently of a lower computed order limit. Preparation
uses the assessed limit, and retained authorization checks that exact price.
Opening replacement retains the same frozen model terms and independently
recalculates the ceiling and all attempt fees before accepting its user limit.

`RISK_OPTIONS_MODEL_CERTIFICATES` is a server-only JSON list of
`OptionModelExecutionCertificate`. Empty configuration disables model execution.
Each installed approval identifies exact context/account/generation, T03/T05,
contracts, structure, maximum groups, validity, underlying feed/time basis,
reference file SHA256, licensed source reference and numerical vendor report
SHA256. `model_implementation_sha256()` hashes the actual installed Shared model,
pricing, input, decimal/economics and semantics sources; an approval for different
implementation bytes is rejected at startup. Current approval is rechecked at
claim/send and must equal the retained approval. Template publication, signatures,
a research result, or browser data cannot install these approvals. Installing
server approval metadata does not itself verify the referenced license/report;
original numerical/vendor/account certification remains a release requirement.

Local adoption and preview use `assessment_phase=PLAN_REVIEW`, requiring fresh
independent evidence and current installed approval. This phase does not require
the current underlying trigger or quote crossing; it cannot prepare, resolve or
authorize an order. Start and recovery use the default `ENTRY` phase. Unmet model
triggers return WAITING without a terminal fence, writer reservation or order;
existing prepared/canceled receipts win concurrent recovery. Frozen model terms
are retained through draft, confirmation and round requests. Numerical/license
and actual account certification remain release requirements; the existing T01
workflow and protection/exit paths remain available.


## Account user settings versus admission evidence

`account_exposure_limits` is the account-owned configuration, not a clipped view
of `account_exposure_budget`. GET returns the saved amounts and settings CAS
version even if no budget exists or its connection generation is old. An
unconfigured account returns null amounts, never policy/default amounts. The
optional budget diagnostics are present only for the requested connection;
`budget_available` is diagnostic and is not an editing permission. Deprecated
`server_*` fields are null and must not be used as input bounds.

Saving requires the authenticated Local API account-access check, finite
nonnegative decimal amounts, and the settings CAS version. It does not require
an activation policy or a reconciled budget. On first save Risk may insert the
same dormant budget lock row used by activation, solely to serialize settings,
financial claims and permanent command receipts in one transaction. It does
not activate an account, collect broker evidence, mutate an existing connection,
clear a halt, change certification, or send an order. Identical retries retain
their original receipts. No schema/data migration or default-setting backfill is
needed; existing settings rows retain their values and versions.

For subsequent opening capacity checks, a saved user configuration replaces the
legacy policy's two monetary ceilings rather than being minimized against them.
Current broker buying power and cash, pending claims, observed open risk, account
permissions, halt/recovery, writer enforcement and fresh source proofs still
apply. Explicit zero is a valid saved limit. Accounts without user settings
retain their preexisting runtime policy behavior until configured. Risk-reducing
operations retain their independent close authorization path.

Activation's non-settings evidence (baseline exposure, phase, certification,
source/revision and validity) remains separately authoritative and cannot be
supplied or fabricated by a settings update. Missing activation evidence can
therefore prevent trading but cannot prevent editing/saving user parameters.
For already configured accounts, renewing a flat PAPER account does not compare
obsolete policy ceilings against one another; all non-monetary renewal proofs
remain mandatory. Unconfigured accounts keep the previous renewal rules.
Changing user parameters neither silently activates trading nor triggers policy
renewal; the next current authorized capacity check reads the new configuration
under the shared account lock. A committed settings update notifies the existing
`risk.options.budget` change topic.


### Settings-backed first activation (independent evidence)

A configured ordinary account no longer needs a second copy of its monetary
limits in `RISK_OPTIONS_ACCOUNT_POLICIES` before first activation. The explicit
runtime activation path reads the saved settings and collects the same
independent Orders writer coverage, enforced Runner fence, then fresh Account
snapshot and final writer observations. It rechecks the settings version under
the account transaction lock and retains the immutable command receipt. Saving
settings itself still does not activate or collect broker evidence.

The new retained authority is explicitly tagged `ACCOUNT_USER_SETTINGS`, with
settings provenance and `INDEPENDENT_FLAT_ACCOUNT` baseline evidence. It does not
claim PAPER/LIVE estimator certification or invent a special execution phase.
A zero baseline is derived only when fresh, complete native option/stock
inventory, unresolved holdings, open orders, ownership and Risk active claims
prove no existing exposure. Stock inventory currently has quantity/provenance,
not a worst-loss valuation. Nonzero external holdings therefore produce
`BASELINE_RISK_EVIDENCE_UNAVAILABLE`; stale inventory produces
`BASELINE_RISK_EVIDENCE_STALE`. This is a missing independent valuation, not a
request for another user amount or permission to close/change those holdings.
No live account was activated or traded by this change.

Existing valid same-connection legacy admission keeps its original independent
baseline/certification, even when non-flat and user settings are now present;
saving amounts must not force migration or invalidate that evidence. Current
user amounts still govern subsequent capacity. Repeating activation at the same
settings-backed connection with a new command refreshes independently observed
evidence but preserves its original baseline proof and active claims; it does
not force an already admitted options position to become flat. Settings-backed authority does
not expire an arbitrary environment amount policy: current Account evidence,
permissions, writer enforcement, dispatch proofs and normal halt/recovery
checks remain mandatory. Original activation proofs are revalidated by kind,
hash, scope and provenance; the kind label alone grants no authority. New
external stock holdings are not silently absorbed by a formerly flat baseline.

Ordinary settings cannot clear a retained special phase, including while
admission is disabled. Option estimator/certification and fee/assignment bounds
remain separately checked by the existing entry pipeline. Likewise settings do
not certify a cash estimator: missing coverage is reported as
`EXPOSURE_ESTIMATE_UNAVAILABLE`, not a demand for duplicate environment amounts.
Legacy unconfigured accounts with valid policies and explicitly selected
special-phase policies retain their existing paths. With neither saved user
settings nor a usable ordinary legacy policy, the error is
`ACCOUNT_RISK_SETTINGS_REQUIRED`, not a hidden environment-amount requirement. The first implementation does not supply a
non-flat external-holding valuation provider; that gap is explicit.


## Native PAPER paid-long cost model (BUG-455)

An account without any explicit entry-policy configuration can use the
Risk-owned `PaperNativeEntryPolicies` provider. It consumes the trusted frozen
execution SPEC, the existing authenticated Runner/Market clients, exact native
qualification and calendar, and separate OPEN / reversed CLOSE `whatIf=true`
observations. No browser/research fee estimate or per-plan environment rule is
installed. Explicit account entry policies (even expired or out of coverage)
retain precedence and never silently fall back.

The first model supports only IBKR PAPER LONG_CALL, LONG_PUT, LONG_STRADDLE and
LONG_STRANGLE: standard SPY/QQQ USD 100-share contracts, every ratio +1, fixed
positive limits, no leg fallback, no model-priced plan, no multi-intent profit
gate, expiry later than the current trade date, same-day due time before the
native cutoff, and overnight DENY. Short legs, verticals, ratio/calendar
structures, expiration-day positions and LIVE do not use this model.

Evidence is explicitly `PAPER_MODEL_ESTIMATE`, model version
`ibkr-paper-paid-long-1.0.0`, `certification=null`. It retains the full SPEC,
calendar, two exact native requests and native fee facts, source-field names,
request/scope hashes and original observation times. Raw hashes detect changes;
they are not broker signatures. Only the authenticated Runner read boundary
supplies provenance. The native maxima cover those exact hypothetical orders;
reserving each maximum for the frozen `max_attempts` is an explicit PAPER model,
not a guarantee of future fees. Unknown maxima, unsupported reverse previews,
non-USD fees, invalid ranges and changed scope remain failures. Research fees,
including zero assumptions, never replace the native source.

`FULLY_PAID_LONG_PREMIUM` funds the frozen adverse debit plus all permitted
opening and closing fee attempts. Native initial margin, when available, can
increase the BP requirement. Missing native margin remains null in the proof;
it is not converted into a broker zero. Assignment cash is zero only because
this supported topology has no short obligations and its holding window has no
expiry; this is not a blanket statement about American option exercise.

The model proof expires no later than 30 seconds after its oldest native
observation and never after the native calendar/order/entry deadlines.
Preparation caches the exact request and proof. Claim/send validate the
retained proof and current model implementation instead of issuing a new
what-if or silently changing its timestamp. Expired old claims remain blocked;
a new authorized attempt may collect new evidence. Retained proofs can be
validated after a Risk restart within their original validity. Ordinary fresh
quotes, Greeks, Account evidence, writer fencing, saved monetary limits,
reservation/claim rules and exit permits remain unchanged.

This change requires the additive broker SDK native-cost DTO, the IB adapter
native-cost producer, and the Shared model contract before the new Risk code
is run. Updating source or passing synthetic tests does not deploy services,
certify a real account, execute a what-if, or send an order.

