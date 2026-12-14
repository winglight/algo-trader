# Option execution facts

## Alpaca paper fee reporting

Alpaca PAPER option fills use the explicit `fee-model:alpaca-paper-options-v1`
policy: self-directed API commissions are zero and paper trading does not
simulate regulatory fees ([Alpaca specification](https://docs.alpaca.markets/us/docs/paper-trading)).
This is a declared simulation policy, not a native commission receipt or an
estimate of live fees. Only correlated `alpaca_paper` executions qualify;
existing fee revisions, LIVE accounts and other brokers are untouched. The
normal inbox transaction records the fee revision and financial outbox event.
`python -m scripts.backfill_alpaca_option_paper_fees` previews missing historical
records; `--apply` records the policy idempotently through the same repository.

Order-history responses now replay these exact option fill revisions and close
allocations through the shared performance ledger. They expose commission from
`commission_decimal`, while the original legacy float columns remain unchanged.
Realized PnL belongs to closing orders; opening orders have no closing PnL.

The Risk protection snapshot also includes current original OPEN fill revisions
from the existing financial journal. Guardian uses those exact fills to compute
entry premium for trailing protection; this does not create a second fill ledger.

`OptionFillRepository` records correlated option leg executions into the existing `order_fills` table. It is an internal Orders component; it does not call a broker, submit orders or accept browser-supplied financial facts.

## Schema and identity

Apply `ATI_OPTIONS_V9_ORDERS_FILLS` from `data/algo_trader.sql`; the public installer carries the same block. Existing rows keep their DOUBLE columns. The four new nullable `DECIMAL(65,12)` columns on each original fill are `quantity_decimal`, `price_decimal`, `commission_decimal` and `price_multiplier_decimal`. Unknown legacy precision is not backfilled from floats. Option rows leave the old financial DOUBLE columns null; legacy float aggregation must not treat them as zero.

`adapter_execution_id = "opt:" + SHA256(JCS([SHA256(JCS([broker, environment, stable_account_id])), full_native_execution_id, canonical_contract_id]))`.

The full native ID is retained, including prefixes and revision suffixes. Account/contract changes produce different keys. Profile and generation changes do not change financial identity. The existing unique `(adapter_id, adapter_execution_id)` remains authoritative.

`option_execution_identity` is immutable revision/provenance history with an FK to the original fill row. `option_fee_revision` records fee revisions independently, including fees that arrive before their execution. It does not create another fill or add contracts. `option_order_account` serializes concurrent financial changes and supplies the durable event sequence; `option_fill_outbox` commits in the same transaction as each new revision.

## Correlation and revision rules

- A fill must match an existing `orders` leg record with `asset_class=US_OPTION`, `sec_type=OPT`, exact stable account target, canonical contract, side and adapter. Its `adapter_metadata.extensions.options_v9` binds `order_group_id`, `leg_id` and `multiplier`.
- Parent BAG summaries, missing leg correlation and synthetic-domain samples cannot create financial fills. The Orders raw inbox retains unmatched facts for later reconciliation. This repository never invents a match by symbol.
- Exact duplicate revisions return the current fill without another financial effect or outbox event. A changed payload under the same revision is a conflict. Higher revisions restate the same row; older arrivals remain in history without replacing the latest projection.
- Attribution is immutable. A native execution or domain fill ID cannot move between orders, groups, legs, contracts or sides. Broker corrections requiring a different identity must be explicit linked native facts, not a silent reassignment.
- A trade bust sets the current exact quantity to zero and retains its original revision evidence. It does not reverse actual commissions without a separate fee revision.
- A missing commission is null. An explicit zero or rebate is preserved. Fee revisions attach to the same financial row even when the fee arrived first; fee order of arrival cannot roll back a newer revision.
- Legacy fill insert/update/reassignment APIs reject `opt:` identities. Read-only legacy rows retain their existing response shape when the new nullable columns are absent.

## Group intake and owned closing quantities

Normal matched-group closes now enter `POST /internal/options/v1/order-groups`
with the Risk credential. `OptionGroupService` fetches the frozen plan and exact
authorized command from Risk, then reads the live close permit before calling
the existing repository. It checks Runner context on both sides. Previous
accepted commands return their immutable receipt without treating that receipt
as permission to send again. The Risk client uses service discovery (`risk` by
default, `ORDERS_RISK_SERVICE_NAME` override) or explicit `ORDERS_RISK_URL` and
the dedicated Orders credential.

`ORDERS_OPTIONS_DISPATCH_ENABLED=true` starts the opening and normal close dispatcher in the
existing Orders lifecycle (off by default). Before SENDING, it queries Risk's
current permit and rechecks the original command, writer epoch and exact owned
allocations under the Orders account lock. Runner independently calls the
broker-runner-only `POST /internal/options/v1/order-groups/authorize-dispatch` at
its native send boundary; the proof lasts at most two seconds and cannot outlive
the original quote or permit.

Opening commands use the Options credential on the same create endpoint; each role is restricted to its action. Orders fetches Risk's retained exact entry command and frozen plan before intake. The dispatcher reads and claims its shared reservation, obtains fresh Risk authority, then persists SENDING under the existing account lock and actual writer lease. Runner's boundary query independently repeats the Risk check; a historical reserve/claim receipt cannot substitute for this proof. Opening recovery uses the same stored receipt/UNKNOWN rules as closing. No browser can provide a plan, balance, lease or risk estimate through this Orders API.

Apply `ATI_OPTIONS_V9_OPTION_DISPATCH` to Orders and Runner. Orders keeps the
immutable Runner receipt and journals its parent status atomically. That status
never manufactures fills: actual leg executions still drive the existing
financial/ownership projection. A transport failure retains SUBMISSION_UNKNOWN
and all quantity reservations. Recovery queries the retained Runner receipt;
it does not call native submit again. Residual/cancel/replacement and terminal
release remain the next parts of the original execution lifecycle.

Apply `ATI_OPTIONS_V9_ORDER_GROUPS` after the exact-fill and writer-lease blocks. `OptionOrderGroupRepository.accept` is an internal transaction boundary for an authenticated caller and server-fetched frozen `OptionExecutionSpec` / Risk `ClosePermit`; it is not a browser endpoint or a broker submission method.

- Admission validates the full immutable command hash, plan hash, economic legs, exact frozen bindings, P0 structure, confirmed quantity/entry limit, action's service role, current Guardian owner/epoch and database-time expiry. A protection session becomes bound to its first basket/round/plan. A normal close permit must bind the exact command, allocations, session, round, target and epoch and have at most ten seconds left.
- The same stable account/command returns its original `CommandAccepted` receipt. Changed contents conflict. An additional OPEN command cannot open the same round again. Replacement admission is still pending implementation and must use the eventual cancel/terminal-reconciliation proof; it must not bypass this round uniqueness check.
- One transaction writes the PENDING group, its original request and frozen plan, an existing `orders` row per leg, immutable `option_order_leg` target/binding records and the `CLAIM_RESERVATION` or `VERIFY_CLOSE_PERMIT` outbox. These rows are correlation anchors; they do not submit separate broker leg orders. Combo limit is not copied into each leg's price. Legacy float quantity/price fields remain null.
- New leg rows use shared `OrderSource.OPTIONS` and an `options_v9.journal_version=1` marker. Legacy cancel/stop-modify, float execution/fee handling and trade-update application reject these journal legs; symbol-context candidate matching excludes them. The Orders raw option inbox owns normalized event replay; the production Runner stream consumer is still required.
- Actual unique OPEN executions create one durable lot per financial fill. Lot identity uses stable account plus fill ID; the source points to the original `order_fills` authority. No quantity is inferred from parent status, broker net positions or an accepted command. Partial fills immediately produce only their actual quantities.
- `OptionFillRepository` now projects lots in the same transaction as each fill/fee revision and its outbox. Each current financial quantity is checked against immutable execution history; group-leg targets, allocation quantities and existing lot attribution are checked against their source command/execution. Fee changes advance the financial/ownership cursor without creating quantity or changing the lot version.
- CLOSE/REDUCE_RESIDUAL must allocate exactly the requested owned, unreserved quantity, from the same account/basket/round/plan/session/leg/contract and original direction. A session's unique active close slot survives Guardian takeover and remains held after fills; this slice has no time-based or automatic release. P0 residual closes cannot remove a protective long while leaving an uncovered owned short. New OPENs cannot oppose another basket's owned position or pending opening order in the same contract.
- Projection deterministically consumes the declared lots, preserving all actual close quantity. Opening corrections/busts may expose a reservation deficit; closing overfills may leave opposite signed exposure. Both remain recorded and require review, rather than clipping quantities or rolling back genuine facts to maintain an artificial balance. Closing busts restore the remaining reserved quantity. Zero-quantity lot rows remain as attribution history.
- Account-level ownership reasons block new admission until reconciled. An exact fill without a group journal is retained as a financial fact and flagged `UNJOURNALED_EXECUTION`; it does not invent a lot. The ownership sequence advances atomically with the financial sequence. This cursor does not assert that all broker pages/raw events/lifecycle events have been received.

Group status derives from retained native status facts and the exact leg projection. The later sections describe the implemented dispatch, terminal reconciliation, replacement and lifecycle attribution services; account/source certification remains separate from these repositories.

## Raw receipts, native links and replay

Apply `ATI_OPTIONS_V9_ORDER_INBOX` after the group block. This adds five tables for client references, raw receipts, broker order links, financial effect ownership and native status facts; the Local/public blocks are identical. Both `OptionFillRepository` and group intake now require this migration.

`OptionEventInbox` is an internal boundary for an authenticated Runner collector and its trusted normalizer. The source adapter must remove credentials before handing over raw bytes. There is no browser ingress or generic JSON-to-fill inference. Integration follows this sequence:

1. `receive(target, source, raw_payload, native_event_id)` commits bounded original byte payloads, SHA256, observed target and local receive sequence. Malformed/unknown bytes and repeated or absent native IDs are retained. This sequence orders local receipts, not native financial events or broker pages.
2. `stage(target, receipt_id, fact)` strictly validates one immutable normalized interpretation. The shared envelopes distinguish `LINK`, `LEG_LINK`, `STATUS`, `LEG_STATUS`, `EXECUTION`, `FEE` and bounded atomic `BATCH`. The raw receipt remains durable if normalization fails. Unknown events remain `RECEIVED` until a supported interpretation is available.
3. `apply(target, receipt_id)` resolves exact correlation and commits the `APPLIED` marker together with native link/status history or the existing financial fill/fee, owned lots, group projection and outboxes. Missing correlation or a sparse bust without prior execution evidence stays `PENDING`. Conflicting identity/revision/evidence is retained as `QUARANTINED`. Database/publication failures leave the receipt available for retry. Repeating a successful apply does not duplicate effects.

Admission persists a deterministic 47-character client reference before any future dispatch. `client_reference` can register an older journal group, but grants no send authority. Native links require both that reference and the complete broker order ID/session namespace. Session keys must come from adapter-native identity (including required IB client/session scoping), not from profile or local generation. A native ID cannot move between groups or between parent and leg; both supplied references must agree. Reconnect/profile changes preserve stable account financial identity. No symbol lookup is used.

An execution received before ACK can resolve through its exact persisted client reference. With only an unmapped native reference it waits for a durable `LINK`, then the same receipt can be replayed after restart. A parent link supplies group correlation only; financial facts still need one exact canonical leg, side and multiplier. Parent/BAG totals never create fills. Independent fees bind native execution/contract to the same immutable financial owner even when they arrive before the execution. Sparse busts recover quantity/premium only from a proven earlier or identical execution revision, and remain pending when that evidence is missing. No price or quantity is guessed.

Broker status facts are retained without imposing receive-time order on broker truth. `ACKNOWLEDGED` arriving after `CANCELED` does not revive the order. Actual complete leg quantities produce `FILLED`; reported parent `FILLED` without those facts adds `ALLOCATION_PENDING`. Busts/corrections recompute progress. Conflicting terminal observations and overfills remain visible. A native leg status cannot terminate a multi-leg group. Group changes publish `PROGRESS_UPDATED` in the same transaction; status observations do not advance the financial sequence. `details` returns `client_order_ref`, `progress_reasons` and exact leg progress.

All non-applied raw receipts and unresolved progress reasons block new group admission. Historical command receipts still replay unchanged. Neither a parent terminal status nor all actual fills releases the active close slot or lot reservation: the subsequent terminal-reconciliation protocol must establish that authority. Late executions are retained and applied even after cancellation.

`pending` returns bounded receipt summaries ordered by the local cursor; explicit `get(..., include_raw=True)` returns evidence. Callers must return to earlier pending pages after links/backfill arrive. An empty queue does not prove all broker pages, fee reports or lifecycle events were received. The Runner-to-Orders journal consumer and source-watermark transport are described below. Native stream/backfill producers, source reconciliation policy, quarantine review/correction workflow and complete ownership HTTP evidence remain pending.

## Runner journal consumer

A native multileg frame is one immutable batch of up to 16 nonrecursive components, with at most one parent status. Canonical child links resolve the exact journal leg; generated child client labels do not replace the parent ATI reference. `LEG_STATUS` is retained in the normalized receipt/result as leg evidence and never changes parent terminal state or creates quantities. Every component must resolve to the same owned order group. Links, all fills/fees, owned-lot projections, financial outbox and the raw APPLIED marker commit together. Any pending component rolls the entire financial transaction back before recording its waiting reason; a conflict quarantines the original frame. Storage failures leave it retryable. Concurrent duplicate frames still create one effect per native execution/contract/revision. Atomic close batches consume only their journaled lot reservations; they do not release the independent terminal reconciliation gate.

Apply `ATI_OPTIONS_V9_ORDERS_CONSUMER` after the inbox migration. The Orders application builds `OptionJournalCollector` with its existing DB session factory and dedicated explicitly authenticated Runner client; it releases its handle and closes its owned client during shutdown.

`POST /internal/options/v1/order-groups/broker-events/sync` is restricted to Options/Risk service credentials and accepts only `{context: ExecutionTarget, limit: 1..100}`. Callers cannot supply financial facts or choose/skip the stored cursor. A bounded call checks Runner context, reads `/broker/options/v1/events/query`, imports that page, replays a bounded pending batch and rechecks context. Missing dependencies are explicit errors, not empty evidence.

A transaction writes the raw copy or normalized interpretation, immutable source event ID/payload, Runner-to-local receipt association and consumer cursor. Gaps and changed duplicate events are rejected. Overlapping pages/concurrent consumers do not duplicate receipts or rewind the cursor. Crash before cursor commit rolls back the whole page; crash afterwards leaves a durable local receipt to replay. Financial application still uses the inbox's separate atomic marker/fill/ownership/outbox transaction. A consumed cursor is delivery progress, not proof every raw event was interpreted or applied.

Replay uses a separate durable scan position and wraps through pending receipts, so unresolved early events do not starve later links or fills. Quarantined and unrecognized raw records remain visible as unresolved. The sync response reports consumed sequence, observed Runner head, backlog, replay count and unresolved count; it does not contain a `complete` claim. Immutable per-source watermarks remain in the source-event history, including incomplete lifecycle/fee windows. A late connection change may reject the HTTP result after financial facts committed; the next generation resumes the same stable-account cursor without repeating effects.

The HTTP collection path is wired. A running-round poller, native Runner callback/backfill producers, source completeness/review policy and full ownership evidence remain required; this endpoint does not activate any broker writer.

## Alpaca original execution aliases

Apply `ATI_OPTIONS_V9_EXECUTION_ALIASES` after the raw inbox block. Original Alpaca WS/FILL facts may carry strict `native_evidence` with source, actual leg order UUID, native asset UUID and symbol. This optional field is omitted when absent, preserving previously retained fact hashes. It is not accepted through a caller-supplied HTTP ingress.

`resolve_execution_alias` runs inside the same account lock and transaction as the financial fill, ownership, outbox and inbox APPLIED marker. A FILL suffix is only a match candidate. Before linking sources, Orders checks stable account, exact native order namespace/leg, canonical contract, frozen qualified binding, side, whole contracts, exact premium, multiplier and group ownership. An equal UUID with different economics or attribution is quarantined. Different complete FILL IDs within the same source cannot collapse merely because their suffixes agree. The same UUID across different canonical contracts remains distinct.

Whichever valid source is first retains its full ID and first financial timestamp as the canonical existing fill identity; the other source records its own full ID and timestamp as provenance. Different cross-source timestamp precision does not rewrite the published revision, while a changed timestamp within one source is rejected. Before this feature, WS UUID fills may already exist: reuse requires their exact retained financial revision and native-order raw/normalized proof. No existing financial rows are mass-renamed. Reconnect/profile/generation changes do not affect financial aliases.

Alias identity/source hashes protect retained mappings, and all new mappings roll back with a failed fill/outbox or later failed batch component. Raw originals remain reviewable. This implementation only handles original executions. Native fee association and correction/bust codecs must resolve through this authority when implemented; an unproven lifecycle/FEE ID is never treated as an execution alias.

## Account ownership evidence

`GET /internal/options/v1/ownership` is restricted to the Account service credential. It requires all explicit execution target fields and their stable hash; duplicate/extra query fields and request bodies are rejected. The shared `OptionOrdersClient.option_ownership` preserves typed exact quantities, reasons, timestamp and checkpoint, validates scope and performs no automatic retry.

The application reuses its existing database and scoped Runner client. It observes the Runner journal head, then holds the stable account lock before reading financial revisions, commands, lots, close allocations and original native linkage proofs. Stored projections must agree with the financial authority; reads never repair lots, consume reservations or advance financial sequences. Original raw and normalized hashes, exact native session/ID and immutable group attribution are required for an owned broker order. Client references alone are not broker ownership.

The shared native order reference is `order_ + SHA256(JCS([stable_account_key,native_session_key,full_native_order_id]))`. Account adapters must use this same reference for their open-order evidence. Reconnection profiles/generations do not change it; native session reuse does. Parent and child orders each retain their proven references.

All current lots, including zero and corrected negative remainders, remain explicit. Pending/quarantined receipts, SENDING/SUBMISSION_UNKNOWN/CANCEL_PENDING groups, allocation conflicts, projection reasons or unconsumed Runner journal events prevent completeness. `unresolved_order_refs` contains local group or receipt IDs; `quality_reasons` explains these blockers. Snapshot work is bounded to 10,000 groups, execution revisions, lots and native links per account; excessive evidence fails explicitly without truncation. Delivery catch-up does not certify broker source completeness. Lifecycle allocation remains unimplemented and is never inferred from expiration or an empty response.

## Exit writer leases

Risk additionally reads `POST /internal/options/v1/order-groups/protection-snapshot`
with a strict context/session/basket/round/plan query. The application reuses the
existing ownership service and account lock, returning exact session lots,
current groups/active close slot and financial/raw sequence together with the
complete ownership evidence. It does not accept quantities or financial facts
from Risk. Guardian first invokes the existing bounded broker-events sync route;
an unconsumed journal head remains a blocker in the snapshot. The Account-only
ownership endpoint keeps its existing role and response contract.

Apply `ATI_OPTIONS_V9_WRITER_LEASES` after the exact-fill expansion. `OptionWriterLeaseRepository` owns a durable lease per protection session, plus immutable command receipts and a transactional control outbox. It shares the stable account lock with financial changes, but does not advance the financial event sequence. Lease mutations never change positions, fills or budget reservations.

- The TTL is 15 seconds and the Guardian heartbeat interval is 5 seconds. All validity checks and deadlines use database UTC time, queried after acquiring locks. Process clocks are not lease authority.
- The first claim creates epoch 1. An unexpired owner cannot be displaced. After expiration every new acquisition increments epoch, including acquisition by the same instance. A Guardian must generate a new instance ID on each process start.
- Renewal requires the current owner, epoch, profile and generation and an unexpired lease. A newer Runner context may claim the same financial session only after expiry, advancing epoch. Older generations cannot reclaim it. Different profiles cannot share a generation.
- Command IDs are permanently bound to the account, session, operation and complete request hash. Retries return the original receipt and expiry, even after another writer takes over. A fresh claim by an already active owner also does not extend the deadline; use renewal with a new command ID for each heartbeat.
- The lease, command receipt and outbox event commit together. Session ownership cannot move between financial accounts. The create token in storage only detects an insert under unique-key locking; it is not a caller-supplied permission or a public epoch.
- `assert_writer(session, target, session_id, epoch, owner=...)` is the transaction-local check for future group admission/dispatch. Call it after locking the account and keep the same transaction through the group mutation. A previous HTTP read or historical command receipt cannot authorize dispatch. Fresh Runner, Risk, quote, policy and owned-lot checks are also required.

The Orders application registers these private endpoints before dynamic group paths:

| Endpoint | Caller | Result |
| --- | --- | --- |
| `POST /internal/options/v1/order-groups/protection-leases/{session_id}/claim` | Risk | Durable `WriterLease` receipt |
| `POST /internal/options/v1/order-groups/protection-leases/{session_id}/renew` | Risk | Durable `WriterLease` receipt |
| `GET /internal/options/v1/order-groups/protection-leases/{session_id}` | Risk, Options | Current stored lease, including its expiry |

Mutations use shared strict `WriterLeaseClaim` / `WriterLeaseRenew` envelopes; GET requires all `ExecutionTarget` fields plus the stable `execution_target` hash. `OptionOrdersClient` preserves these types, validates response scope and never automatically retries writes. A transport failure can occur after commit; recover with the same command ID and then verify the current fence.

Configure distinct explicit `risk`, `options` and `orders` credentials using `ATI_OPTIONS_SERVICE_TOKENS`. Role is derived from the bearer token, never from a caller role header. Only Risk may claim/renew. With an `orders` credential the application builds a lazy, dedicated Runner client using existing `ORDERS_BROKER_RUNNER_URL` / `BROKER_RUNNER_URL` configuration and closes it during shutdown. A claim without a positive expected epoch requires a verified Runner context before and after the write. For an existing lease, renewal and a claim with a positive expected epoch use the Orders transaction and its account, profile, writer and emergency fences. The emergency status read also uses retained Orders state. This lets Guardian retain or recover the writer during a broker interruption while group admission and native dispatch continue to enforce current connection and financial evidence.

Current scope covers exact financial persistence, normal exit-writer leases, group intake, execution-owned lots/closing reservations, durable raw correlation/replay, broker/leg progress and Account ownership HTTP. Runtime group orchestration, source completeness/review, terminal release/replacement, lifecycle allocations, emergency takeover with user authorization and dispatch remain O01 work. No broker writer has been activated by these slices. Real broker completeness and account mapping remain required for end-to-end admission.

## Ordinary stock/future routing

`ConfiguredCashExposurePlanner` routes all ordinary STK/FUT submissions and modifications to existing strategy Risk/EE and native broker checks before any option context, cash policy or budget lookup. There is no MNQ/QQQ routing exception and no capital, margin or balance gate added by this separation. Configured position quantities remain native hard caps. Option-owned delivery closes retain their explicit ownership/reduction proof; previously admitted unknown cash sends retain their original durable journal and cannot be resent through the ordinary path. Option group admission, Guardian, writer leases, risk limits and recovery remain independent.

## Shared admission for legacy orders

`OrdersServiceResources.exposure_admission` accepts `LegacyExposureAdmission`. The existing unified `submit_order` calls it after legacy validation and pending persistence, before any stock, future, crypto spot or perpetual broker callback. `modify_stop_order` also crosses this hook. The optional resource is not constructed or enabled by default; this integration alone does not certify all account writers or enable coordinated trading.

Apply `ATI_OPTIONS_V9_LEGACY_ADMISSION` after `orders` and `option_order_account`. `ExposureDispatchRepository` uses the stable Orders account lock and an immutable request/reserve receipt to persist `PREPARED → RESERVED → SENDING → ACKNOWLEDGED/UNKNOWN`. A globally unique order ID, per-account command and reservation prevent rebinding. Once a record crosses `SENDING`, neither a restart nor a timeout permits another send. There is no dispatch TTL or automatic financial release.

The server-owned `ExposurePlanPort` must return a conservative estimate bound to the complete normalized submission, execution target and current Account checkpoint. `None` selects the ordinary product domain or an explicitly disabled legacy cash account. Missing option-owned cash policy/estimation still fails. A previously admitted order cannot bypass its journal after a policy change. Actual signed quantities and asset classes are checked independently of the planner. Opening requests cannot claim ownership from a closing/reduce-only flag. Coordinated modifications currently fail until replacement/adjustment evidence exists; disabled accounts retain their original path.

Reserve and initial claim use stable command identities across lost replies. A separate fresh claim command rechecks independent Account evidence and the current halt before dispatch; an old successful receipt is only historical evidence. Context, estimate lifetime and the complete submission hash are checked again, including lifetime/hash after waiting for the local send lock. The committed claim must bind this exact legacy order. Transport errors, cancellation and acknowledgement persistence failure retain financial exposure; Orders does not label a coordinated unknown send as an ordinary failed submission. Reconciliation is required to resolve it.

An admitted send now passes an `ExposureSendIntent` to the existing order callback. For USD cash-stock buy limit orders, Orders builds its normal native request, retains the complete exact command using `ATI_OPTIONS_V9_NATIVE_DISPATCH`, and calls `BrokerRunnerClient.place_guarded_stock_order` with the explicit Orders service credential. The Runner independently verifies `/internal/exposure/v1/orders/authorize` and Risk's fresh dispatch proof before the native boundary. This proof endpoint permits only the `broker-runner` principal and checks the current Runner context before and after reading the stored command. Other coordinated asset writers remain unavailable until their guarded path is implemented; noncoordinated orders use their existing callback.

The planner and account activation remain explicit resources. Production qualification/fee policy, all-writer activation, production option preparation, owned reductions, replacement adjustments and authoritative terminal release remain required before activation. The connected send test uses real Orders/Risk/Account/Runner HTTP and MariaDB with explicit policy/market/native fixtures; it is not Paper or Live certification.

## Cash-asset estimate planning

`CashExposurePlanner` implements the planner port for qualified USD cash-asset buy limit orders. It calls an explicit server `CashPolicyPort`, `CashInstrumentPort` and the shared Account client. Only a current policy explicitly declaring the account disabled may return `None`; missing policy, fees, instrument evidence or account readiness is an error. Policy and qualification providers must use authenticated server sources. They are not automatically created from order metadata, a generic adapter manifest or the presence of these classes.

Shared `estimate_cash_opening` computes full quantity × limit price plus opening and emergency-close fee upper bounds, reserving that amount in cash, buying power and maximum loss. It grants no leverage discount or presumed closing proceeds. Qualified multiplier must be one; quantity/price must match instrument increments. Both fee bounds are explicit and scoped by instrument, currency, maximum quantity and maximum notional; null is unknown, while zero is an explicit policy value. No default fees, conversion from USDT/EUR, market-price proxy, sale/short estimate or derivative margin estimate is supplied. Those cases need their own certified estimators or owned-reduction proofs.

Qualification bounds the estimate to at most 30 seconds, and the claim also expires no later than its fee and account policies. Account reads cannot extend those deadlines. A retained request keeps its exact command, original fee policy and inputs after a lost reply; a newly configured fee policy does not reprice or extend it. Dispatch still checks current policy/readiness and the original expiry. The native broker remains responsible for its final order acceptance; full-cash estimation is not a broker margin approval. Limit semantics were checked against the [Alpaca order documentation](https://docs.alpaca.markets/us/docs/orders-at-alpaca).

Apply `ATI_OPTIONS_V9_CASH_ESTIMATION` after `ATI_OPTIONS_V9_LEGACY_ADMISSION`; it adds nullable evidence/hash columns without changing older records. Cash plans atomically persist the original policy, qualified instrument, fee bounds, normalized financial inputs and result with `PREPARED`. Reads verify the hash, reproduce the deterministic arithmetic, and match the exact claim/context/payload/quantity; rewriting the evidence hash alone cannot make a changed amount valid. Full normalized order metadata remains bound by the submission hash. Legacy floats are encoded as fixed-point decimals without float arithmetic, including small quantities normally displayed in exponent notation.

Real Account/Risk HTTP and MariaDB tests cover this planning/dispatch chain, including budget competition and lost responses. Native qualification, authenticated policy/fee provisioning and activation health remain integration work; `cash-limit-v1` is not registered as a certified production source by default. This legacy cash estimator does not authorize market orders, shorts, futures or perpetuals. Ordinary stock/future orders use their independent strategy Risk/EE and guarded native path described above. No production writer coverage or account certification is asserted by this slice.

## Terminal option reconciliation

Risk can POST `/internal/options/v1/order-groups/terminal-reconciliation` with `ProtectionTerminalRequest` (exact protection query and current Guardian owner/epoch). Orders independently refreshes Account through `option_account_client`, or the discovered Account service with the Orders credential. Browser-supplied balances or positions are not accepted.

Under the Orders account lock, the current writer, journal progress, group states and exact owned lots are checked again. Every group needs an applied original native parent terminal fact, and Account must observe it after that event and exclude the native order from open orders. All selected lots and remaining close reservations must be zero, with complete source/ownership reconciliation. Parent status or zero positions alone cannot finish the round.

The original evidence and hash are persisted in `option_terminal_reconciliation` (part of `ATI_OPTIONS_V9_ORDER_GROUPS`) in the same transaction as close-slot release and outbox. Consumed allocations and financial revisions remain intact. A reconciled session cannot accept a new group; a transport retry may produce a fresh evidence receipt without repeating the slot release. Risk independently checks current Account/Orders again before releasing its reservation. Missing fees remain provisional and do not erase ownership evidence.

The existing open/fill/protect/close flow now reaches durable CLOSED and RELEASED using this endpoint. Broker responses and source completeness are still explicit fixtures. Cancellation/replacement, residual handling, never-opened cancellation and recovery after later financial corrections remain subsequent original requirements.

## Guarded native cancellation

POST `/{group_id}/cancel` accepts strict context, command_id, expected_version and reason. Options may cancel opening groups; Risk may cancel either action. Orders reads the current Guardian, checks its own writer fence and exact group revision, then persists the cancel command/receipt/outbox and CANCEL_PENDING under the account lock. The accepted command retains the exact original group and verified native parent. No closing allocation, close slot or account reservation is released by this request.

The existing dispatch worker sends the cancel through Runner. Runner must independently call the Broker-Runner-only `/authorize-cancel` endpoint for a fresh proof, valid at most two seconds and bounded by the writer lease. Quote expiry and global entry halt do not prevent canceling an existing native order. A dedicated durable cancel attempt blocks duplicate native writes; ACK recovery reads retained evidence only. Pending/unknown cancels stop being scheduled after the order itself reaches terminal status.

The broker acknowledgement is REQUESTED or NOT_CANCELABLE, never a synthetic CANCELED event. Original native order/fill evidence continues through the existing journal and governs terminal reconciliation. Unknown native identity or send outcome remains unresolved. Cancel-before-send, remaining-quantity replacement, residual handling and emergency ownership remain original follow-up work.


## Remaining-quantity close replacement

Risk calls `POST /internal/options/v1/order-groups/replacement-reconciliation` after the original CLOSE reaches CANCELED, REJECTED or EXPIRED. Orders requires original native terminal facts for every group, independently refreshed Account evidence and the current Guardian writer. The durable receipt binds the prior group, financial checkpoint and exact consumed allocation quantities. Reconciliation releases only unused reservations; consumed quantities remain in ownership projection. Later changes to that consumption remain visible and require reconciliation.

The old group retains its active close slot until intake of the new Risk-authorized group. That transaction validates the stored receipt, current financial sequence and released allocations, transfers the slot, reserves the remaining owned lots and stores the unique old-to-new link. Each intent counts actual authorized dispatch attempts against the frozen `max_attempts`; unknown sends cannot become a replacement. Apply the updated ORDER_GROUPS SQL block for the allocation consumption baseline and reconciliation/link tables.

The existing main flow now exercises a two-group close with one group filled before cancellation, one remaining-group replacement and final closure/release. It uses real HTTP/MariaDB with synthetic broker responses. Manual reprice orchestration, opening replacements, unsent cancellation and residual liquidation remain separate original work items.


## Cancellation before native dispatch

The existing cancel endpoint also accepts a PENDING group whose admission phase is still PENDING. Under the same account lock used to begin dispatch, Orders requires no submission receipt, native order links, status facts or execution rows. It stores an `OptionUnsentCancellation` in the existing cancellation journal, moves the group to CANCELED/ABORTED and writes its outbox atomically. The worker excludes that command; a stale direct dispatch cannot claim funds or start sending. Entering SENDING or UNKNOWN always requires the existing broker reconciliation path.

The local receipt has an explicit NOT_SENT kind and the exact original order, cancellation request, issuer and Guardian identity. Terminal reconciliation verifies that receipt against the retained journal and still refreshes independent Account evidence. It does not invent a native cancellation or raw broker event. Closing allocations remain held until the existing replacement/terminal reconciliation path handles them.

The existing main flow now cancels an accepted opening before sending, lets Guardian close/release it, and proceeds to the ordinary trading round. Preparations that never reached Orders are handled by the no-intake terminal proof described below.


## Terminal fence for unaccepted preparations

Risk may supply its exact retained OPEN command in `ProtectionTerminalRequest.unaccepted_command`. Under the existing Orders account lock, reconciliation requires no group, lot or opening fill for that protected round, complete current journal/ownership and independent Account agreement. The ordinary terminal receipt commits before the lock is released. Its existing intake check prevents later group admission for that session, so there is no gap between proving absence and fencing delayed submissions.

This is a no-intake proof with an empty terminal-group list; it does not create a synthetic group, native terminal fact or broker request. Any accepted group rejects this mode and must use its actual cancellation/terminal evidence. The existing table and authenticated Risk endpoint are reused without SQL changes.


## Residual successors

Replacement reconciliation now has a `FLATTEN` purpose in addition to ordinary remaining-quantity replacement. It can prove the terminal opening before the first residual close, or a completed/canceled close before the next reduction. Original native terminal evidence and current Account/financial quantities are still required. A closing predecessor retains its slot until successor intake atomically transfers it, reserves only the actual owned lots and records the unique link; an opening predecessor has no close allocation to release.

Residual single-leg commands retain REDUCE_RESIDUAL and close-only position intent. Existing intake verifies lot ownership, rejects excess quantities and prevents selling protective long quantity while leaving an uncovered owned short. The original native-attempt cap remains enforced. No new tables or broker writer paths were introduced.


## Manual close repricing

Options requests a normal CLOSE price change through Risk's `POST /internal/options/v1/protection-sessions/{session}/replace/{group}`; Risk forwards the typed request to Orders `POST /internal/options/v1/order-groups/{group}/replace`. The request binds context, command ID, expected group version, new signed limit and an observed quote hash. Orders saves the immutable instruction and cancellation in the same account transaction. Duplicate command IDs return the original accepted receipt. Apply the updated ORDER_GROUPS SQL block for `option_reprice_request`.

For a directly confirmed opening, Options calls Orders without a Risk reservation or writer approval. Orders cancels the previous order, verifies the terminal parent and the contracts' broker positions, then transfers the round slot to one successor for the actual remainder. The successor retains the original contracts, ratios, deadline and price review, with the signed limit from the user's amendment. A late fill is checked again before dispatch. Risk observes the same round and runs the user's exit rules against actual filled exposure.

After original terminal reconciliation, the retained instruction accompanies the replacement receipt. Guardian uses a fresh quote and rechecks exit slippage and native tick before issuing the successor permit. Intake marks the instruction REPLACED with the new group; residual liquidation or final closure supersedes unused instructions. The observed quote is an audit reference, not fresh execution authority. The existing main flow now reprices the remaining close quantity to -0.25. Opening repricing and reservation adjustment remain the next original work item.


## Opening price replacement

Options may now use the existing `POST /order-groups/{group}/replace` for OPEN. Orders checks the original signed limit plus `max_adverse_slippage`, retains the instruction with its cancellation, and exposes pending instructions in the protection snapshot. A flat canceled opening with an active reprice stays PREPARED until the entry deadline unless an exit is requested; it does not release the round prematurely.

Risk requests `replacement-reconciliation` with purpose OPEN_REPLACE, reusing original terminal/account evidence and the durable reconciliation table. Quantity comes from actual opening fills across the round; unbalanced legs cannot become another opening. Once Risk has reassessed and adjusted the reservation, Options submits the new exact command. Intake atomically transfers `open_round_key` from the terminal predecessor, records the unique replacement link and completes the price instruction. Financial sequence changes block admission or dispatch; the native send boundary enforces max_attempts for both entry and exit intents. The existing main flow now replaces an opening after one of two groups has filled, then completes ordinary closing and terminal release.


## Late exposure after terminal reconciliation

Financial projection now creates `option_protection_recovery` in the same account transaction when a previously terminal session again owns nonzero quantity. Original fills, close allocations and terminal receipts remain intact. PENDING notices add `TERMINAL_EXPOSURE_RECOVERY_REQUIRED` to ownership quality; PENDING and ACTIVE notices block new option admission and native entry dispatch across the account.

Risk-only `POST /order-groups/protection-recoveries/query` accepts the exact context and returns a bounded list. `/protection-recoveries/activate` requires the current writer plus independently read Risk recovery state, after Risk has restored its reservation and frozen admission. Activation removes only the recovery-pending quality marker. Existing source, ownership and allocation discrepancy reasons continue to block unsafe exits.

The permanent closed-round fence still rejects OPEN. It permits CLOSE/REDUCE_RESIDUAL only for the activated recovery intent, using ordinary exact permits, owned-lot reservation and the one-time native send gate. Successful terminal reconciliation closes the recovery notice in the same transaction. The existing main flow now receives the original canceled opening's final matched fill after CLOSED, restores protection, closes that actual quantity and reconciles CLOSED again. Apply the updated ORDER_GROUPS SQL block; no financial history is deleted or rewritten.

## User-authorized emergency takeover

Options-only `POST /internal/options/v1/order-groups/protection-leases/{session}/emergency-close` accepts `OptionEmergencyRequest`: exact context, command ID, current Orders lease `expected_version`, audited reason, and the authenticated user's subject/confirmation ID/time. Options must derive this authorization from the explicit emergency action; an ordinary service call or AI-fee interaction is not user confirmation. The confirmation must be within five minutes. Risk/Options can read `/emergency-status` with the exact context. This implements the internal foundation; the Options user endpoint/UI remains in its original work package.

Orders retrieves the frozen spec and reservation binding from its retained OPEN. Under the account lock it requires an expired lease, advances the epoch, persists issuer EMERGENCY and retains any existing close slot and exit intent. New option intake/entry dispatch is frozen across the account. An ACTIVE emergency prevents normal claims and renewals even after its own lease expires. Apply the updated WRITER_LEASES SQL block for `option_emergency_exit` and its immutable event history.

The Orders emergency worker starts alongside `ORDERS_OPTIONS_DISPATCH_ENABLED`, renews on the existing five-second/fifteen-second schedule, and reads its own journal plus independent Account and Market services. Market uses discovery `market-data` or explicit `ORDERS_MARKET_URL`. It cancels inherited orders, waits for original terminal facts and independent account agreement, then reuses FLATTEN reconciliation, actual owned-lot allocation, frozen slippage/tick/attempt limits and the existing native dispatcher. A previously retained pending cancel can receive audited emergency authorization without changing its immutable command or native identity; SENDING/UNKNOWN recovery remains read-only. An existing close consumes the same attempt budget after takeover.

The close authority is stored before intake and is independently fetched by the Runner's existing Orders dispatch gate. No Risk response is needed for the emergency exit. Unresolved orders, financial/Account differences, missing prices or broker connectivity retain the exit intent and entry freeze with a blocking reason. Flat terminal proof closes the emergency and relinquishes the writer; it does not itself release Risk's reservation. Returning Guardian first reads this result, acquires a new epoch and performs ordinary independent final reconciliation/release.

The existing HTTP/MariaDB main flow now includes Risk unavailability, expired-lease takeover, cancellation of an inherited working close, exact remaining close and Guardian return/release. Broker responses and account certification remain fixtures.

## Reconciliation of changed released consumption

Risk-only `POST /internal/options/v1/order-groups/allocation-reconciliation` takes the existing exact protection query and current writer. It reconciles `EXECUTION_AFTER_ALLOCATION_RELEASE` after every order in the protected round is terminal, using original native terminal records, current execution revisions and independently refreshed Account observations. Account may retain the allocation-review marker (and a pending late-exposure marker); unknown sources/orders, position differences, overclosed lots, conflicting native terminal facts or delivery differences are not waived. The financial/raw sequence must remain unchanged while evidence is collected.

Apply the updated ORDER_GROUPS SQL block. The original `released_consumed_contracts` is preserved. Each immutable `option_allocation_reconciliation` receipt contains the before snapshot, independent Account, terminal references, current fill revisions, old/new consumption and previous proof reference. Mutable allocation projections point to that proof; every ownership read validates the pointer and exact contents before using reconciled consumption. No execution, original allocation, original release quantity or earlier replacement receipt is rewritten.

Guardian and Orders emergency exit stop existing working orders before this reconciliation, then resume the ordinary remaining-quantity exit. Existing slots, native attempt limits, financial sequencing and terminal release rules remain in force. The original main flow now combines a late opening execution with a canceled close's fill bust after closure, retains the old release baseline, reconciles two actual remaining groups and finishes the same recovery/terminal path.


### Independent option journal consumption

When the existing `ORDERS_OPTIONS_DISPATCH_ENABLED` switch is enabled, Orders
also starts `orders.option-events` with its dispatch and emergency workers.
This read/replay task does not depend on an Options page or a Guardian sync
request. It selects up to 100 persisted account scopes per pass, uses each
account's latest retained writer-context generation, and calls the existing
bounded `collect` method. Runner still verifies the exact current context before
and after reading; no default account/profile or automatic generation change is
introduced. An expired writer lease does not discard late financial evidence.

The existing raw receipt, feed cursor, pending replay and unique financial
transactions remain the authorities. Process restart resumes those durable
cursors; the in-memory account cursor only controls iteration fairness. Each
pass reads at most 100 feed events per account. The application cancels and
awaits this task before closing its Runner client and database resources.
Native activity acquisition/backfill and account/source certification retain
their separate original work; this loop does not claim complete broker history.


## Account writer coverage evidence

Risk alone can POST an ExecutionTarget to `/internal/exposure/v1/orders/readiness`. Orders checks the independent option group writer, its current target guard and its Runner/Risk authorities. Ordinary stock cash policies and fees are not prerequisites. The existing five-second wire evidence retains legacy field names, with an empty `cash_policy_hashes`; it certifies option-group wiring only. Risk still combines it with option Runner/account evidence and its own option limits before option activation.


## Native external close attribution

Orders also recognizes standalone IBKR execution callbacks for a completely
closed option lot. The source must prove no managed order reference, one
unique opposite execution per contract, fresh zero broker quantity, and a
single matching owned lot. Any reserved close slot needs its original native
terminal proof. The collector books the external execution and all exact
duplicates atomically, with the Account checkpoint and prior lot quantity.
Orders retains the original receipts and projects the exit price and
quantity without creating an order or assuming an unreported commission.
Partial positions, competing lots and uncertain broker facts stay pending.
The Orders migration is mirrored in both canonical installation schemas.

## Explicit lifecycle attribution

`POST /internal/options/v1/lifecycle/allocate` is Options-only. Its strict request
contains the account context, command ID, current event revision reference,
previous allocated revision reference (or null), and explicit owned-lot quantities.
Orders independently refreshes Account before taking its financial account lock;
callers cannot provide broker cash, share quantities, source evidence or readiness.

EXERCISE, ASSIGNMENT and EXPIRATION retire actual unreserved option quantities.
The frozen standard contract determines delivered shares and strike cash; all
attributed amounts must sum exactly to the broker event. Native quantities never
become synthetic fills, and unrelated/external holdings are not automatically
assigned. Corrections retain the preceding receipt and replace that activity's
current allocation only with an explicit lineage match. Subsequent fill/bust
corrections still replay; deficits are retained and flagged for review.

An explicit Account correction with zero option quantity, delivered shares and
cash can replace a previously allocated event using an empty allocations list.
It requires the exact previous revision, source/activity, contract and kind;
a new zero event, an omitted row or an unlinked empty request cannot clear lots.
Orders retains a new immutable receipt, restores the former option-lot effect,
updates group/outbox versions and runs the existing late-exposure discovery.
This consumes normalized authoritative evidence; it does not invent an IB Flex
cancellation type or treat a missing report row as a broker reversal.

`option_lifecycle_allocation` retains the complete independent Account proof,
request, immutable receipt, hashes and financial sequence. Allocation, option
lot projection, group versions and outbox commit together. Retries recover the
original receipt. `POST /internal/options/v1/lifecycle/query` returns bounded
receipt pages to Options, Account or Risk, including correction history.

Delivered stock and cash stay `REVIEW_ONLY`; ownership reports
`DELIVERED_ASSET_REVIEW_REQUIRED` even after the option quantity reconciles. This
operation neither trades delivered assets nor adds another cash debit or fee.
An unallocated new broker revision remains blocking in Account. Broader lifecycle
types and broker-source completeness are not inferred by attribution.

## Account fee attribution

The existing journal collector also reads authenticated Account fee pages after
execution replay. It retains immutable native fee records and complete source
pages in `option_account_fee_receipt`, with persistent delivery/replay cursors.
An Alpaca fee with an explicit execution ID can attach only to one retained
option execution, either directly or through its validated REST/WS alias.
Unreferenced, unmatched or conflicting fees remain pending for reconciliation.

Multiple native fee components are summed with Decimal into a new fee revision
on the same fill. Attribution, the exact commission projection and financial
outbox commit together; retries and restart do not add another charge. A fee
projection owned by another source is never overwritten. The projection keeps
the execution's economic time for cost restatement; original native fee dates
and timestamps remain in the Account page. Fees stay PROVISIONAL without source
finality, and this operation does not change Account cash or create executions.

Orders ownership includes verified `allocated_fee_refs`; after Account refresh,
its existing fee list reports ALLOCATED for those records. Missing fees or source
completeness are not inferred from successful allocation. Empty allocation refs
are omitted from the wire to preserve previous evidence serialization.

## Filled cash-order reconciliation

The cash reconciliation worker now retains terminal orders with positive fills
in `order_cash_reflection`. Local whole-share executions must have native IDs,
USD prices and a total quantity exactly matching the native terminal order.
The original admitted order, native observation and complete execution list are
bound by the proof hash; Risk reads them independently through the authenticated
`/internal/exposure/v1/orders/reflection-evidence` endpoint.

After Risk returns REFLECTED, Orders atomically saves the immutable receipt and
updates the original order's terminal state. Completed records leave the worker
scan across restarts. REFLECTED removes duplicate cash/BP deduction and retains
the full original position-risk claim; it is not a flat-position release. Zero-fill
terminal cancellation continues to use the separate existing RELEASED path.

## Owned cash reductions

An admitted USD stock SELL/CLOSE now reserves specific whole-share executions
from reflected original BUY orders. Existing entry attribution links (or an
explicit parent entry order) identify the requested position; Orders verifies
the original native instrument, strategy owner, fills and reflected Risk receipt.
The account lock serializes `order_cash_reduction` and `order_cash_close_lot`, so
another close cannot consume already reserved or closed quantities. A caller's
reduce-only flag alone is insufficient.

Risk independently reads `/internal/exposure/v1/orders/reduction-evidence` at
reserve, claim and dispatch; Runner still requires both service authorizations.
The close reserves the configured fee bound without assuming sale proceeds and
adds no position risk. Verified reductions bypass entry halt and the position
risk ceiling while retaining account, funds, identity and quantity checks.
Native terminal reconciliation consumes the filled allocation and releases only
its unfilled quantity. The original entry risk remains until a separate proof
shows all of that entry's owned executions have closed.

The same background worker reads completed closing allocations and constructs
`/internal/exposure/v1/orders/flat-evidence` only when every original entry fill
is fully consumed by terminal closes. Risk independently verifies all buy/sell
Account activities and its admitted closing claims, then releases the original
entry and related zero-risk close claims atomically. Partial closes retain the
entry claim. `order_cash_risk_release` saves the immutable proof and release
receipt, so a restart or lost reply resumes settlement without another release.

Unsent cash opening amendments use `LegacyExposureAdmission.revise_unsent`
with an explicit command_id and observed Orders version. The original cash
estimate, policy, claim and receipt are retained with the freshly calculated
replacement before any Risk call. Only RESERVED orders without a native
send payload are eligible. A pending amendment blocks ordinary prepare and
the final begin_send boundary; response loss resumes the retained request.

Risk's Orders-authenticated POST `/internal/exposure/v1/reservations/{id}/adjust`
accepts `ExposureAdjust`: context, command_id, expected_version,
previous_claim_hash and a complete replacement ExposureReserve. It independently
reads Account and rechecks current budget/context/checkpoint and the complete
replacement amount under the shared account lock, excluding the original
reservation from totals. Only unclaimed, unexpired HELD cash openings with the
same owner, original admission command, instruments and direction may change.
The same reservation ID is retained; amounts, exact payload/claim hashes and
resource version change atomically with the command receipt and outbox.

Orders applies only the matching checked receipt and retains an immutable
amendment record before the next first send. Applied commands replay the original
receipt. Transport uncertainty remains PENDING; an explicit rejection can unblock
the original only after Risk proves its claim unchanged. Orders that have crossed
the send boundary continue to require native terminal reconciliation; this API
cannot edit them. Install the synchronized LEGACY_ADMISSION amendment table and
the EXPOSURE command constraint update before enabling the new path.

IB Activity Flex imports and configured report reads also retain explicit
option trade cancellations from Trades execution detail. The original trade
must be uniquely linked by origTradeID (and origTransactionID when present),
with reversing quantity and matching native contract, original price and date.
Runner archives the original XML and publishes a pending raw journal receipt;
normalization resumes after restart and requires matching retained TWS
execution evidence. A matched cancellation posts a sparse bust revision to the
existing Orders ledger, restating the original execution time and retaining
independent fees. Overlapping reports cannot book the cancellation twice.

Later TWS revisions of the cancelled execution family remain unresolved for
reconciliation instead of colliding with the bust revision or restoring the
position. Missing/ambiguous original rows do not infer a cancellation. The
LIFECYCLE_EVIDENCE installer block now includes broker_option_flex_trade_cancel;
install it before enabling the updated IB normalizer. This does not certify
account source completeness or turn provisional commissions into final fees.

Closed-day IB Activity Flex Trades execution details now reconcile native
commissions to FINAL fees through the same Runner journal and Orders fee ledger.
Runner matches the retained exact TWS execution, quantity, premium, multiplier
and currency, checks proceeds/taxes/commission against net cash, and retains
the original XML. A report must be generated after its coverage day; intraday
reports remain unresolved. Statement generation is kept as a local ordering
value, while fees retain the original execution's economic UTC time.

Financial fee revisions are sequenced independently of native execId revisions
under the existing account lock. A later statement can correct a commission
without creating another execution or changing owned lots; retries and older
callbacks cannot downgrade the current statement result. Explicit cancellation
rows do not prove the net commission/refund, so that fee reconciliation remains
pending rather than inferring a refund. This uses the IB [Trades field
definitions](https://www.ibkrguides.com/reportingreference/reportguide/tradesfq.htm).
Install the synchronized RUNNER_NORMALIZATION broker_option_fee_revision and
LIFECYCLE_EVIDENCE broker_option_flex_fee tables before enabling this path.

Unreferenced Account fees now have a reviewed attribution port. Local user GET
`/options-api/v1/baskets/{id}/fees/pending` returns retained fee identities,
hashes and reasons. POST `/fees/allocate` takes fee_key, fee_hash, fill_id,
expected_fee_revision and reason with Idempotency-Key. Options checks basket
ownership, derives the current context and authenticated reviewer, and calls
Orders' private `/internal/options/v1/fees/query|allocate` typed ports.

The original fee amount and currency come only from the authenticated Account
receipt. Orders checks the exact source hash, unallocated state, actual fill,
same basket and current fee revision. Explicit native execution references keep
their automatic path. An existing fee projection from another source cannot
be overwritten. The reviewed component joins the same Decimal fee aggregate;
financial revision, attribution and immutable review command commit together.
Replays return the original receipt and stale versions return 409. Reviewed
ownership references retain the source page and financial audit. Fees remain
PROVISIONAL; this operation does not change position quantity or Account cash.
Install the ORDERS_CONSUMER option_account_fee_review table before use.


## Reviewed IB account fee components

The existing Local fee review API can now attribute an immutable IB Flex account
fee/credit to a selected exact execution while preserving its native commission.
The request still carries only fee identity/hash, fill, basket, expected financial
revision and the review reason. The server obtains amounts from authenticated
Account receipts. Original account cash and fill quantity remain unchanged.

IB native commission revisions and reviewed Account fee subtotals retain separate
source versions in `option_fee_component_source`. The sole financial projection
remains `option_fee_revision` plus existing order_fills commission_decimal. Account
components sum once; native commission corrections replace only the native base,
then reproject the total with the next financial revision. Duplicate/older native
versions cannot remove reviewed fees or credits. Source proof retains independent
versions, original times/raw references and the resulting financial revision.

Account components remain PROVISIONAL; review does not certify final fee-source
completeness. Missing commission is retained as an absent source rather than an
invented zero source. A later native commission joins the existing components.
Historical Account-only receipts and ordinary native-only fees remain readable;
when needed the current pre-existing source is retained before combining it.
Local/public installer fee-source tables match. Allocation receipts, source proof,
financial projection and outbox commit under the existing stable account lock.

The original Account/Orders/Local HTTP flow now continues IB fees through the
same review operation: native 0.60 + fee 0.12 - credit 0.02 = 0.70; a later native
0.62 revision produces 0.72. Rebuilt handlers and duplicate/old native observations
retain the same financial result and owned quantities. No new broker order or
acceptance scenario is introduced.

## Manual attributed delivery-stock exit

`delivery_close` retains a frozen Local-approved lot/revision and reserves whole
shares in `order_delivery_close`, under the original account lock. It reuses
`OrderExecutionService.submit_order`, the cash estimator/admission, independent
Orders/Risk dispatch authorizations, original native stock writer and the stock
terminal/reflection worker. It never creates an option OrderGroup or allocates an
ordinary stock-entry lot to the delivery exit. Server-retained intent, rather than
client metadata, selects `delivery-owned-close-v1`.

Both long SELL/CLOSE and short BUY/CLOSE require exact attributed quantity and
independent fresh qualified native inventory, with aggregate active stock-close
capacity checked in Risk. Buyback reserves limit notional plus the configured
close fee; sell reserves the close fee, with zero incremental position risk.
Only the attributed-stock review reason may accompany this proof; other Account
gaps still block admission. Risk dispatch proofs use the same database clock as
Orders and Runner, retaining the two-second authorization bound.

ACK/UNKNOWN retains the original reservation. Existing terminal/reflection
evidence determines actual closed quantity and releases the remainder. Settlement
updates the option ownership checkpoint and emits `DELIVERY_STOCK_EXIT_SETTLED`
with the original delivery event/lot and stock order identities, atomically.
Historical balance reads verify the retained terminal/reflection receipt and
actual local fills. Reversed/reduced native delivery quantities cannot erase
reserved or executed exits; conflicting revisions require reconciliation.


Round financial evidence (2026-10-09)
------------------------------------
The existing private research-snapshot reads latest round-scoped lifecycle
attributions and delivery balances under the original account snapshot lock.
Settled stock exit facts retain reflected native execution quantity/price and
original execution time; current fee values come only from commission_decimal
with explicit USD currency, never the rounded legacy commission column.
Proven delivery exits preserve native reported commissions before that legacy
rounding, including later corrections, using existing fill insert/update paths.
No new table, stock ledger or synthetic option execution is introduced.
