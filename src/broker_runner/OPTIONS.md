# Options Runner read boundary

2026-10-12 local installation: the Runner Dockerfile now installs the Broker SDK
and Alpaca/IB adapter wheels emitted from the current checkout. Previously its
runtime still requested 1.0.0/0.1.0/0.2.0 although the builder emitted
1.1.0rc1/0.3.0rc3/0.4.0rc1, so installation could not resolve those old wheels.
The local `ati-options-local-runner:engineering-rc10` image built successfully;
an offline application factory check found all four current package versions
(including Shared SDK 0.2.0rc10) and 109 routes. Original deployment/import
checks passed (46 tests plus the service import checker). This is installation
evidence; it does not establish a native account connection or certify trading.

## Normal option opening and close dispatch

Orders now uses `/broker/options/v1/orders/submit` with the exact accepted group
command. Runner queries Orders' independent dispatch authority, including the
frozen plan and Risk-validated quote/permit, and requalifies native contracts on
the existing verified adapter connection. The native DTO preserves groups,
ratios, exact open/close intents, signed limit and stable `atiopt_` client reference.
Slippage is already incorporated in the authorized limit and is not added again. Opening authority references the committed reservation; closing references its separate permit. Orders independently obtains Risk's current authority for either action. The confirmed entry window is checked again at the native boundary, including after queue waits; all existing capability certification and one-use gate requirements remain in force.

The optional adapter send port is `submit_option_order_guarded(request, gate)`
with `submission_gate_version=1`. It must await `gate.prepare()` after native
preparation/queue waits and consume the existing single-use gate immediately
before the native write. Runner checks connection/generation/payload and obtains
a fresh Orders proof at that boundary. An old unguarded submission method is
not a fallback.

`ATI_OPTIONS_V9_OPTION_DISPATCH` stores a unique account/group/command/client
attempt before native send, including the exact native payload and approval.
Acknowledgements are retained; exceptions after that boundary remain UNKNOWN.
`/broker/options/v1/orders/receipt` recovers only a stored acknowledgement and
never starts a send. The current main-flow check executes the actual Alpaca
adapter's guarded REST writer and acknowledgement parser with a synthetic HTTP
response. It retains original acknowledgement bytes and decodes native links
without creating executions. Alpaca's remaining readers/capabilities, the IB
implementation and account certification remain B01/B02 work. Alpaca now has
actual catalog qualification, exact option snapshots and account reads, used by
the same main flow with synthetic native HTTP responses. Its capability report
remains IMPLEMENTED; the fixture's certified branch and completed journal inputs
are explicit test inputs, never published account evidence. The adapter now declares the optional protocol; Greeks and reconciliation
certification remain prerequisites for entry, not for discovering read capabilities.
Alpaca's existing `/history` route now uses its native bars/trades reader,
including exact bindings, decimal values and page tokens. The optional bar
timeframe defaults to `1Min`; its source is explicitly `provider_native`, with
half-open time bounds. Page exhaustion does not certify coverage or supply
historical quotes.

`/broker/options/v1` is a private service API, separate from the legacy broker routes. Adapter-facing requests use closed `options/1.0` DTOs from `algo-trader-broker-sdk`; the durable feed uses separate strict Shared SDK journal envelopes. All normalized monetary values are decimal strings. The shared `BrokerRunnerClient` has typed methods for every read route and never falls back to the legacy float/symbol endpoints.

## Account certification records

Finite IB snapshots keep their request-owned subscriptions alive after an
initial unavailable bid/ask callback, until both prices arrive or the existing
qualification timeout expires. Missing prices still remain missing on timeout;
zero bids remain valid observations. Streams continue to emit missing/current
updates independently. Native Paper verification through Runner HTTP and Local
Market now returns SPY 2026-10-16 770/775 Call frozen quotes and both raw model
observations, while keeping these research reads non-executable.

IB retail `openOrder` and what-if responses may leave the institutional-only
`openClose` field empty. Preview, acknowledgement, cancellation and recovery
accept an empty echo while keeping the exact retained request's OPEN/CLOSE
intent and all account, reference, quantity, price and contract checks. A
nonempty contradictory direction is still rejected. Preview reports
`IB_OPEN_CLOSE_NOT_REPORTED`; this does not authorize a new position or replace
Risk's owned-lot close allocation. See the [IB Order reference](https://ibkrcampus.com/docs/tws-api/ref/order).

2026-10-11 native Paper what-if checks for SPY 2026-10-16 770 Call and the
770/775 Call debit combination now return normally. The broker returned unset
initial margin and no commission currency, so both amounts remain unavailable;
they are not interpreted as zero funding or fees. These are `whatIf=true`
observations, with no executable orders or account certification activated.

`BROKER_RUNNER_OPTIONS_CERTIFICATES` is a server-owned JSON array of reviewed
`option-account-certificate/1` records. It defaults to `[]`; neither HTTP callers
nor a successful fixture run can issue a certificate. Configuration is consumed
on Runner startup, and removing/changing a record requires a Runner restart.
Existing connection generations fence requests from the previous process.

Each record pins broker, PAPER/LIVE environment, stable option account ID,
adapter ID/version, the native capability revision and (for IB) the current
server API version. It contains reviewed_by, reviewed_at, expires_at,
evidence_kind (`ENGINEERING_FIXTURE`, `BROKER_PAPER` or `BROKER_LIVE`), features
with immutable SHA256 evidence references, permitted feeds, and explicit P0
shape/tick evidence. Optional account approval includes approval_level,
permitted_structures and trading_entitlement. `certificate_hash` is the canonical
SHA256 of the complete normalized record without that field. The schema is
defined in `options_certification.AccountCertificate`; a content hash preserves
the record, and does not independently prove the operator's evidence genuine.

The original reviewed broker evidence must be retained by the operator at those
references. Runner archives the consumed normalized certificate in its existing
account-scoped evidence table before publishing capabilities or permissions.
Read clients and normal dispatch use the same certified-read path and capability
revision. Expiry, account/environment/version mismatch or a changed IB server
version restores native capability reporting. Native DENIED/UNSUPPORTED statuses,
read-only trading, unknown data entitlement and missing Greek time/model/unit
facts remain authoritative. Account-state completeness is not upgraded.

Engineering evidence yields FIXTURE_VERIFIED and cannot grant account approval
or pass the PAPER/LIVE trading gate. Only explicitly supplied reviewed broker
records can supply their matching certification level. P0 shapes remain one or
two legs, ratio one, native routing, no native replacement/mixed open-close;
certification does not add unsupported order types. This code consumes evidence,
and does not certify or activate any actual account by itself.

## Reviewed IB calendar cutoffs

`BROKER_RUNNER_OPTIONS_CALENDAR_RULES` defaults to `[]`. Server-owned
`option-broker-calendar-rule/1` records supply the original design's explicit
broker rules, separately from ATI close/entry buffers. Each record binds the
stable IB account/environment, adapter version, SPY or QQQ, expiry/non-expiry
day, inclusive date range, and exact native New York session open/close times.
Entry, close and exercise cutoffs are explicit HH:MM values; source_url,
checked_at, valid_from, valid_until and rule_revision preserve their provenance.
`rule_hash` is the canonical SHA256 of the record without that field.

The current account certificate's calendar feature must reference that rule_hash.
Runner also checks current source validity, the complete requested trading day,
exact retained contract qualifications and matching native liquidHours. Missing
or ambiguous rules preserve specific blocking reasons; a regular-session rule
cannot silently apply to a half day. The rule and the native/result calendar
proof are retained in the existing account archive. Responses pin both native
calendar and rule revisions and cannot outlive the account certificate/source.
Local Market continues using the shared deadline algorithm and confirmed buffers.

Exercise instructions may have a cutoff after option trading has ended. The
broker DTO now permits that time on the same New York market day, while entry
and close cutoffs must still lie inside the native session. This does not extend
trading hours or enable exercise/DNE instructions. No cutoff defaults or actual
account certification are introduced by these empty configuration settings.

## Native lifecycle evidence

Apply `ATI_OPTIONS_V9_LIFECYCLE_EVIDENCE` and the updated Account schema section.
The existing DB lifecycle constructs `OptionLifecycleArchive`; private account
and lifecycle reads receive its internal retention callback. Original activity
pages, contract metadata and joined native records are stored by stable account
and SHA256 before interpretation. These records are separate from the order
execution journal and do not create fills or owned delivery lots.

Alpaca reads OPEXC/OPXRC, OPASN and OPEXP, paging OPTRD separately because an
option event and its delivery can share the full native activity ID. Matching
requires the same ID/date, the exact qualified underlying, signed share count
and strike cash. Unknown or incomplete records remain unresolved. The native
broker date is retained as `effective_date` with `effective_at=null`.
Account reads collect lifecycle pages before the latest position snapshot.
`OptionActivityPage.complete` describes that page traversal, not source closure;
account lifecycle completeness remains false pending independent reconciliation.
The existing assignment flow now uses native HTTP parsing, this archive and
Account projection/storage with synthetic external responses.

## Native order and position reconciliation

`/reconciliation` now invokes Alpaca's native orders/positions reader. Runner
supplies an internal resolver backed by `broker_option_dispatch`, recovering the
original command and leg identities from the retained exact native request.
It verifies the stable account, command hash, group quantities, price and leg
intents. HTTP callers cannot supply these associations. An old request is read
evidence only; its expired submission permission never authorizes a new send.

The reader combines current open orders with descending option order history.
Native `before_order_id` pagination preserves orders sharing a timestamp;
subsequent pages apply the requested lower time bound locally. Each matched
order's original JSON object bytes enter the existing durable event sink and
status/link codec. Unknown external orders remain unresolved. Native cumulative
quantities never create financial executions.

Open-order account DTOs retain the native namespace and full ID; Account uses
the shared stable-account reference function also used by Orders. Position and
order completeness are reported separately from executions and lifecycle,
which remain incomplete here. This read does not release reservations or
resolve uncertain submissions by sending another order.

The existing Guardian main flow checks native ACK/open positions and terminal
order/flat positions, applying the actual codec and Orders transaction. Broker
HTTP responses and the fixture's raw-delivery queue remain synthetic.

## Scoped quote subscriptions

Market calls `await BrokerRunnerClient.stream_option_quotes(QuoteSubscription)`
with exact qualified contracts, full connection scope, OPRA/INDICATIVE feed and
an owner lease. `POST /broker/options/v1/quotes/subscriptions` returns a typed
lease and Redis stream reference. The client attaches its Redis listener before
the first authenticated heartbeat activates native acquisition, renews every
third of the lease duration, and closes through `/{subscription_id}/stop`.
Both heartbeat and stop require the same Market role, scope and owner;
legacy stream control routes cannot operate these subscriptions.

Runner uses its existing stream manager, orphan watchdog and Redis publisher.
It checks the connection while waiting and before every quote publication.
The client validates envelope sequence, scope, contract and feed. Native errors
end the subscription instead of silently reconnecting across a quote gap.
Always close the returned iterator in `finally`. Expired leases, cancellation
and application shutdown release the native subscription; the last consumer
closes that feed's socket. This adds no broker credentials or separate runtime.

## Identity and deployment prerequisites

- Enable the existing database profile registry with its verified account binding and an explicit active profile in Redis. Missing registry, account verification, selection or switch-gate evidence fails closed.
- Local broker account identity uses stable keyless SHA-256 indexes. No credential encryption key or account HMAC key is needed. Legacy identity/history rows remain retained; account discovery never relabels them based on a masked display.
- Apply the `ATI_OPTIONS_V9_RUNNER_CONTEXT` schema block in `data/algo_trader.sql` (also shipped in the public installer). Identity is unique per broker/environment/native-account hash. No raw native account reference is stored in these tables or returned by the API.
- Inject distinct per-service bearer credentials through `ATI_OPTIONS_SERVICE_TOKENS`. The caller's role comes from its credential, never from caller-supplied headers or JSON. The client must explicitly receive its own `options_service_token`.
- The active adapter must explicitly declare and implement the optional `options/1.0` extension. Legacy `supports_options` or method existence alone does not enable this API or certify trading.

## Read flow

1. Account, Orders or Market calls `establish_option_context(OptionContextRequest)`, specifying broker/environment, profile ID, verified profile-account alias and profile revision from the existing account-management registry.
2. Runner matches fresh native account identifiers from the connected adapter to that verified binding. It never chooses the first returned account. It maps the match to a durable stable account ID and acquires the connection generation under an account row lock.
3. Every subsequent request carries the returned scope: stable execution-target hash, account, environment, profile and expected generation. Runner checks local connection state, current Redis selection, switch gate, profile revision and the durable generation before and after each read. Reconnect events invalidate in-flight reads even when the adapter reuses a timestamp.
4. Runner supplies `OptionVerifiedAccount` to the adapter internally. Native account references cannot be injected by HTTP callers. The adapter must bind requests using this verified mapping.
5. Repeating the same active connection returns the same generation; replacing the process, profile or connection increments it. A retired connection cannot reclaim a newer generation. Late shutdown of the old process cannot retire its replacement.

| POST suffix | Client method | Allowed services |
|---|---|---|
| `/context` | `establish_option_context` | Account, Orders, Market |
| `/guard` | `guard_option_context` | Account, Orders, Market |
| `/capabilities` | `option_capabilities` | Account, Orders, Market |
| `/account/permissions` | `option_account_permissions` | Account |
| `/account/state` | `option_account_state` | Account |
| `/contracts/query` | `list_option_contracts` | Market |
| `/contracts/qualify` | `qualify_option_contracts` | Market |
| `/snapshots` | `option_snapshot` | Market |
| `/history` | `option_history` | Market |
| `/calendar` | `option_calendar` | Market |
| `/reconciliation` | Retired (410). Account and Orders consume the option journal. | Account, Orders |
| `/lifecycle/query` | `option_lifecycle_events` | Account |
| `/events/query` | `option_journal_events` | Account, Orders |
| `/activities/backfill` | `backfill_option_activities` | Account, Orders |
| `/activities/interpret` | `interpret_option_activities` | Account, Orders |

Responses are revalidated at both ends. Contract economic hashes and query filters must match; qualification accounts for every requested contract; snapshots account for each contract exactly once as quoted or missing and preserve the requested feed. History preserves data kind, contract set, time bounds and feed. Missing lifecycle evidence remains incomplete. These checks do not replace Market's executable-price freshness, calendar or entitlement gates.

The account evidence routes preserve full contracts, raw carrying-cost units, native buying-power fields and lifecycle correction lineage. Account performs exact normalization and reconciles against Orders ownership. The adapter must retain raw references/hashes and report independent completeness of positions, orders, executions and lifecycle activity.

## Calendar evidence and daily deadlines

Market now exposes `/internal/options/v1/calendar` through the shared
`OptionMarketClient.calendar` method. The domain request contains the frozen
context, legs, bindings, New York trade date and separate ATI close/broker/entry
buffers. Market requalifies the contracts on the active connection, reads the
native calendar through Runner and returns hashed source evidence plus
`due_at` and `entry_deadline`. Both service and client recompute the policy
deadlines using the existing shared `session_deadlines` algorithm.

Calendar sources include URL, review time, validity interval and rule revision.
The native calendar and the broker's entry/close/exercise cutoffs remain
separate from ATI buffers. Closed days, stale rule evidence, unavailable cutoff
facts and uncertified capabilities return reasons without usable deadlines.
Alpaca's versioned Trading API rule review currently expires on 2026-11-07;
special-session expiry cutoffs require their own verified broker rule.
Consumers must refresh expired evidence and check the requested trading date
at execution; calendar evidence itself does not authorize orders. The
production capability remains IMPLEMENTED, not account certification.

## Durable event journal and delivery

Apply `ATI_OPTIONS_V9_RUNNER_JOURNAL` after the connection schema. The application constructs `RunnerOptionJournal` from the existing DB session factory, and clears the handle before closing the DB. There is no second financial ledger: exact cash/quantity authority remains the existing Orders fill rows.

Trusted native collectors must first call `receive` with original redacted byte payloads and an independently verified observed target, then call `normalize` with a supported exact fact. Raw receipts have random IDs, SHA256 and original profile/generation provenance. Repeated or absent native IDs are retained. Unknown/malformed payloads do not disappear because normalization failed. There is no HTTP endpoint allowing callers to inject broker facts.

Every raw receipt appends a `RAW` delivery event. Successful normalization later appends a separate `NORMALIZED` event; modifying the raw row alone would lose events already passed by a consumer cursor. One raw interpretation is immutable, and parallel duplicate normalization appends only one event. Stable-account locking occurs before any consistent-read snapshot, so a waiter sees previously committed normalization. Each stage commits its receipt/update, sequence and outbox atomically. Connection history proves the observed target; valid delayed facts from retired generations may be retained, but cannot authorize current requests.

`/events/query` accepts `JournalQuery {context: ExecutionTarget, after_sequence, limit}` with an explicit full target and a limit of 1–100. Service authentication and the independently retained account/profile/generation scope are required; reading immutable evidence does not require that historical connection to remain active. The `JournalPage` contains a contiguous, checksummed sequence, `head_sequence`, `next_sequence` and `has_more`. It caps payload batches near 16 MiB and rejects gaps, altered bytes, cross-account evidence or cursors ahead of the durable head. The shared client performs the same integrity checks and never retries the transport automatically. Execution callers still guard the current connection before and after consuming evidence.

`SourceWatermark` is separate evidence per source, dataset, query hash, bounded range and source observation ID. It preserves the provider cursor, unresolved references, reconciliation time and captured journal boundary. Missing pages/unresolved references cannot claim `source_complete`; future timestamps are rejected. New source observations append history; an existing source observation cannot change its payload. A complete EXECUTIONS window does not imply complete LIFECYCLE, FEES, POSITIONS or ORDER_STREAM evidence. Neither an empty page nor `has_more=false` is a broker-completeness claim.

Orders consumes this feed through its authenticated collector and durable local cursor. The source journal/HTTP/consumer path is implemented and tested. Remaining native financial codecs, overlap-window backfill scheduling, stream-gap recording, command/order-ref execution journal, source reconciliation policy and lifecycle normalization still require implementation before unattended trading.

### Native callback binding

The optional `BrokerOptionsExtension` now requires `set_option_event_handler(verified_account, handler)`. Its `OptionRawEvent` is an immutable in-process callback with an explicit observed scope, source, optional full native ID and bounded original bytes. It is not an HTTP DTO or financial event. After verifying a connection, `RunnerOptionContext` installs a closure bound to that target and the application's journal. Repeating context establishment does not replace an unchanged sink. A connection change detaches future delivery; already captured callbacks can append historical evidence using their original verified generation. The sink rejects mismatched event scope and acknowledges only after the journal transaction succeeds.

The existing Alpaca adapter captures original bytes before SDK JSON/model coercion and snapshots the sink before crossing its thread queue. It routes explicit stock frames through the existing callback, while option/unclassified frames require durable storage. The SDK's invisible reconnect is disabled for this receive loop so connection failure reaches the adapter/Runner fence. Full native IDs are preserved; a parent mleg summary is never interpreted as a leg execution.

The synthetic integration test drives the pinned official SDK receive loop through the real adapter, Runner MariaDB journal, authenticated feed and Orders MariaDB inbox, then resumes the consumer after restart. Scope mismatch, rebind with queued old frames, malformed records and storage failures have dedicated coverage. Both production adapters now declare `options/1.0`; Runner still rejects incomplete handshakes. Unsupported operations report capability errors, and fixture certification is never used in production.

### Qualification-backed native normalization

Apply `ATI_OPTIONS_V9_RUNNER_NORMALIZATION` after the journal block. It adds immutable qualification evidence, a compact raw interpretation queue and a durable fairness cursor. The migration seeds old raw receipts from their original delivery sequence; new raw receipts, queue entries and delivery outbox commit together. Qualification results enter this store only after the existing authenticated qualification route verifies exact economics, requested contracts, adapter and scope. Lookup uses account/adapter/native contract ID/symbol together and verifies the retained payload hash. Multiple economic identities for one native key remain ambiguous.

The application installs `RunnerOptionNormalizer` into the verified connection context. After raw persistence, the adapter's `decode_option_event(event, resolve_contract)` receives the captured historical scope and a Runner-owned qualification resolver. The adapter performs no new broker I/O. Shared `native_event_facts` is the single conversion into private Orders facts; parent links, canonical child links, exact leg executions and parent/child statuses form one bounded `BATCH`. Before commit, the same account lock used by qualification writers protects a second check of every used binding's hash and economic uniqueness. An ambiguity introduced while decoding cannot slip into the journal. Raw normalization, its delivery event and successful queue outcome commit together. Missing qualification, malformed or unsupported records retain their bytes and reason; storage failures propagate without acknowledging completion.

Qualification completion and authenticated journal reads run bounded replay (at most 100 receipts) using the persistent scan cursor. Earlier unresolved records cannot starve newer valid frames, and the scan wraps so late evidence can resolve older receipts. This is event interpretation, not broker backfill or proof that all sources are complete. Concurrent repeated decoders append one immutable interpretation. Orders atomically applies a whole batch, so a later unmatched/conflicting leg cannot leave an earlier leg's financial effect committed.

The Alpaca implementation covers supported trade update statuses and original executions. Single/multileg identity requires exact native UUID/child/symbol/qualification agreement; whole-contract quantities and premiums use exact decimal input. A native parent fill without actual leg executions remains nonfinancial and causes `ALLOCATION_PENDING`. Child state is retained separately and cannot terminate a combination. No commission, revision, trade bust, exercise or assignment is fabricated. Native nanoseconds are floored to the domain's microsecond representation while raw timestamps remain intact. Source completeness, financial corrections/fees/lifecycle and the complete adapter extension remain unfinished.

### Original REST activity pages and durable continuation

Apply `ATI_OPTIONS_V9_RUNNER_ACTIVITIES` after the journal/normalization blocks. The application installs `RunnerOptionActivityBackfill` using the same DB engine. The authenticated `/activities/backfill` route takes `ActivityBackfillRequest {context, scan_id, range_start, range_end, page_budget}`. Only Account and Orders can call it. Windows must be in UTC, end no later than the database clock, and span at most 31 days. Each call acquires at most ten pages, and a scan is capped at 10,000 pages. Callers cannot supply a native cursor or raw broker payload.

A scan ID permanently identifies one stable account and exact query. Reusing it continues the server-owned cursor; changing its window fails. After an exhausted scan, use a new scan ID with an overlapping window to observe late postings. Alpaca's `after`/`until` range concerns **creation time**, not the activity's settlement `date` or execution `transaction_time`. Do not filter records using those other fields, or treat adjacent non-overlapping windows as a proven gap-free history. Reconnect/day-end/expiry scheduling and completeness policy still require implementation.

`read_option_activity_page` returns the original unfiltered `/v2/account/activities` bytes with its captured verified query. The adapter uses its existing Paper credentials, a fixed Paper host, page size 100, ascending order, one request timeout and an 8 MiB byte ceiling. It neither follows redirects nor retries implicitly. The Runner commits the complete page and a metadata/hash receipt before `index_option_activity_page` parses it. Strict Decimal JSON indexing records every native type/full ID and its exact UTF-8 byte span; unknown types and equal IDs across different types remain available. Missing IDs, malformed arrays, duplicate type/ID, cursor echo or cycles cannot end a scan. A short nonempty page still advances to its final **full** ID; only an empty JSON array exhausts acquisition.

Index rows, accepted page number, cursor/count changes and separate EXECUTIONS/FEES/LIFECYCLE incomplete watermarks share one transaction. Parse/outbox failures leave the raw page recoverable. Concurrent workers retain their observations but accept only one next page; stale captures remain in the archive. Reconnecting to the same stable account can index a previously committed page under its original captured scope after the current request passes the generation guard. Network failure leaves the last accepted cursor intact; an in-flight connection change retains the page but fences cursor advancement for that request.

The progress response deliberately reports `pagination_exhausted` separately from `source_complete=false`, with `ACTIVITY_NORMALIZATION_PENDING`. This acquisition archive does not inject whole pages or stock/lifecycle records into the Orders financial inbox. Qualified original FILL promotion is described below; lifecycle classification, corrections and release evidence remain subsequent work. No full activity ID is reduced to a UUID suffix in this path.

### Qualified REST execution promotion

Apply `ATI_OPTIONS_V9_ACTIVITY_INTERPRETATION` after the activity archive. The migration queues previously indexed FILL items; newly indexed FILL items enter the queue in the page transaction. `/activities/interpret` takes `ActivityInterpretRequest {context, limit: 1..10}` and is restricted to Account/Orders credentials. The caller cannot inject native facts or set the replay cursor. The application installs `RunnerOptionActivityInterpreter`; a durable per-account cursor wraps through unresolved work so missing evidence does not starve later activities. Response counts refer to this FILL queue, and `source_complete` remains false regardless of those counts.

The interpreter verifies original page/capture/index/span hashes, then asks the existing adapter for the activity's exact native order. `read_option_order_evidence` uses a canonical order UUID and `GET /v2/orders/{id}?nested=true`, with the same scoped Paper client and bounded original-byte transport. The complete response and observed scope are committed before interpretation. Current generation guards surround acquisition; a changed connection can leave durable historical proof but cannot authorize the old request to publish it. Successfully used order evidence can be reused; altered stored bytes or query metadata are rejected.

The native codec checks the actual activity type, order ID, side and symbol against this raw order. For a parent, it identifies one child inside that exact order response, then verifies the child's asset UUID and canonical contract through retained EXACT qualification. It uses only activity `qty`/`price`/`transaction_time`, retains the complete activity ID, and does not infer parent status, cumulative deltas or fees. Standalone children without a parent reference still need an existing exact Orders native link; generated child labels never become parent authority. A proven equity order is excluded from the option feed. Missing qualification, ambiguous children, malformed responses and unknown asset classes remain pending; non-FILL types stay in the original archive for their own codecs.

Before publishing, the account lock protects another check of every used original page/order hash and qualification's economic uniqueness. The RAW receipt, NORMALIZED delivery, normalization queue state and activity-to-receipt mapping commit together. A failed outbox rolls back the complete promotion while leaving original archive/order bytes. Concurrent workers publish one pair of events per activity observation. Overlapping scans retain new provenance; Orders resolves matching REST/WS originals atomically against its existing financial identity. This is original execution support, not correction/bust/fee/lifecycle completeness or autonomous recovery scheduling.

### Native submission boundary

The internal `RunnerOptionContext.guarded_stock_order` port pins a copy of the order, its full payload fingerprint, the verified native account, active adapter/profile and established connection. It requires a separately supplied current admission-authority check and the adapter's explicit `submission_gate_version=1` extension. There is no fallback to the ordinary stock writer and no HTTP route accepting a caller-supplied gate or authority callback.

`SubmissionGate` is a single-use in-process object. Its asynchronous authority and durable-generation checks run after connection/preparation and, for Alpaca, after the backend concurrency queue. Immediately before calling the native SDK, the adapter consumes the gate with a synchronous connection/payload check. Cancelling a still-queued request invalidates the gate so a late worker cannot submit. Once consumed, cancellation cannot prove that a native write did not happen; existing SENDING/UNKNOWN recovery must retain financial exposure.

Both the compatibility and external IB clients submit once after obtaining their connection. Native exceptions return `broker_order_outcome_unknown`; they no longer enter the reconnect/retry helper. The Runner HTTP handler and shared client preserve this code. Read/connect operations retain their existing recovery behavior. The actual Alpaca 0.43.5 client disables its internal rate-limit retries per write request without changing concurrent read settings, and bounds write network calls by the configured request timeout. Transport/server failures or malformed successful responses remain unknown; explicit HTTP rejections are separate. Timeout handling may look up the original client order ID but never resubmits it.

### Admitted cash-stock transport

Apply `ATI_OPTIONS_V9_NATIVE_DISPATCH` after the Orders admission and Runner connection schemas. The Orders-only `/broker/exposure/v1/stock` route accepts an exact `StockDispatchCommand`; amounts remain decimal strings until conversion into the existing broker DTO. It uses the existing guarded adapter port and never falls back to an ordinary writer.

The Runner independently calls Orders `/internal/exposure/v1/orders/authorize` and Risk `/internal/exposure/v1/dispatch/authorize` using its own `broker-runner` service credential. Orders verifies the persisted SENDING command and complete native payload. Risk re-reads Account evidence, the current budget/checkpoint/halt and the exact COMMITTED reservation under its account lock. These fresh proofs last at most two seconds, also bounded by the original estimate and account evidence. They are checked again after waits and immediately before native invocation; historical claim receipts are not new permissions.

`broker_stock_dispatch` durably binds account/order/command/reservation/client-order ID before native submission. A retained acknowledgement is returned for the same command after restart. SENDING and UNKNOWN never automatically resubmit or expire. Missing/changed receipts retain the original financial commitment for reconciliation. Application startup constructs the service from the existing DB/context and discovers Orders/Risk through the existing registry; shutdown closes those clients. No static service endpoint or anonymous credential fallback is added.

This connected path currently covers admitted USD stock buy limit orders. Coordinated-account activation, production qualification/fee policy, option groups, additional asset/reduction writers and complete connection-switch coordination remain pending. The integration uses actual HTTP services and MariaDB with explicit policy, market and broker fixtures; it does not certify or connect a Paper/Live account.

Current scope implements identity, generation, read transport, durable event delivery and the Alpaca raw callback portion, including application startup/shutdown and Account/Orders collector integration. Full order preview/submission/replacement, remaining native producers and leases, Orders ownership HTTP and vendor extensions remain separate work packages. Synthetic adapter tests are fixture evidence only; no broker or account is certified by these tests.

### Native account fee evidence

The existing `OptionLifecycleArchive` also retains original non-trade USD FEE pages and object bytes. Alpaca reads fees during scoped account collection before refreshing current balances/positions; the internal retention callback persists bytes before normalization. `NativeAccountFee` carries exact fee cash (the opposite of native cash movement), full activity ID, subtype, native time or date, optional native execution ID and raw hash. Account stores these as unallocated reporting evidence. No fill, fee revision, source completeness or trading permission is inferred. Unsupported fee records retain raw evidence and report fee-specific quality reasons separately from position reconciliation.

## Guarded option cancellation

Orders-only `/orders/cancel` and `/orders/cancel-receipt` use the strict shared cancellation envelope. Runner recovers the original native request from its dispatch store, checks fresh Orders authority and the same connection/generation, and records broker_option_cancel before the write. The existing one-use submission gate is consumed after adapter preparation and queue waits. A lost outcome stays UNKNOWN and is not automatically resent.

Alpaca's guarded cancellation verifies the original exact native parent, legs and client reference through a fresh native read before issuing one DELETE with the existing account credentials. Original read bytes reach the event sink. As specified by the [Trading API cancellation reference](https://docs.alpaca.markets/us/reference/deleteorderbyorderid-1), 204 accepts a cancel request and 422 means the order cannot be canceled. Neither response is treated as proof of order terminality. Normal order reconciliation supplies that proof. The existing main flow uses the actual REST method and guard with synthetic external responses, followed by the existing fills and terminal closure.


For Guardian residual reductions, dispatch qualifies only the exact command legs from the frozen spec. A certified single-option execution shape also supports buying back an owned short; this is selected only for a closing command and does not admit naked short openings. The existing signed-price, one-use gate, stable client reference and durable native receipt path remain in use.

## IB read foundation

The existing IB package provides explicit-account SPY/QQQ contract discovery,
conId qualification and `IBKR_LIVE` snapshots through its existing IB client.
Local's legacy adapter entrypoint delegates to the same implementation; the
entrypoint in its manifest is preserved. Read callbacks require the unchanged
connection and verified managed Paper account, without reconnect/replay.

The package declares `options/1.0` for verified context establishment and
implemented reads. Unsupported paged activities/lifecycle, replacement and
exercise return explicit capability errors. Native callback recovery remains
on the reconciliation route. The fixture walkthrough exercises actual ib_async
objects without a Gateway; it supplies no account or trading certification.

IB account reads now use native multi-account request IDs scoped to the verified
Paper account and their end callbacks, not the legacy account cache. The
existing non-trade evidence archive callback retains decoded account/position/order
observations before returning a checkpoint. AvailableFunds uses its explicit
semantics; account position conIds are requalified and native avgCost keeps an
UNKNOWN unit. Stable permId references project through Account's existing order
identity hashing. API downloads do not certify manual-order visibility or
execution/lifecycle/fee coverage. The same native read walkthrough is consumed
by the real Local Account projection; the protocol declaration does not change
these source-completeness or account-permission checks.

## IB native order preparation

Apply the updated `ATI_OPTIONS_V9_OPTION_DISPATCH` block before this Runner
version. The existing broker_option_dispatch row now retains an immutable native
preparation payload/hash alongside the semantic option request. The IB-specific
preparation contains current native clientId/orderId, verified account, orderRef,
exact OPT/BAG objects and original request fingerprint. A second preparation on
the same SENDING row is rejected. This is an internal gate callback, never a
caller-supplied HTTP preparation or order ID.

Runner passes its certified execution shape to the IB gate. The adapter validates
shape limits/tick and decimal-to-double round trips, then persists the preparation
before consuming the gate and invoking the actual synchronous native transport.
It waits for a free transport slot and rechecks current authority after waits.
Native submission never uses the legacy reconnect/retry wrapper.

Missing native acknowledgement makes the existing dispatch row UNKNOWN, retaining
its reserved ID and payload for read-only recovery. Initial openOrder/error
observations are retained as IB_OPTION_SUBMISSION. The decoder qualifies each
leg through retained Runner evidence and uses IBKR_PERM_ID; BAG leg references
are explicit permId:conId native pairs, not separate broker child orders. These
facts link orders and project statuses; BAG parent totals do not generate fills.
Original IB execution/commission callbacks are implemented below; revision, cancel and recovery sources remain B02 work.

### IB ongoing original executions and commissions

The existing verified-account event binding now attaches to native wrapper
callbacks before ib_async deduplicates executions or mutates reports. Immutable
`IB_OPTION_CALLBACK` observations retain callback data, observation time and the
captured scope. These are decoded native observations, not original socket bytes.
The serial drain commits raw evidence through the existing Runner sink; a storage
failure keeps the pending observation and blocks further guarded submissions.

Only OPT execution conIds with retained exact qualification create financial
legs, using actual shares/premium, full original `.01` execution IDs and permId
parent correlation. BAG aggregate callbacks and parent filled quantities create
status facts only. Explicit associated USD commissionReport observations map
through the SDK's optional native fee collection into existing Orders fee facts,
using the native execution time for stable association and PROVISIONAL finality.
Changed amounts without native revision authority remain conflict/review evidence.
Pending-price/correction records are not treated as new original executions;
revision lineage, cancellations, recovery and source completeness remain pending.

The existing native submission walkthrough now exercises callbacks and the
actual Runner journal/normalizer/Orders collector. Its accepted single-leg order
reaches FILLED with 2 contracts at 1.25 and 0.65 commission; the BAG callbacks
normalize their actual leg fills separately from their parent net summary.
Synthetic transport and policy fixtures remain explicit; no Gateway is used.

### IB guarded cancellation and finite recovery

Runner's existing `broker_option_cancel` record now optionally retains native
preparation and its hash. IB checks a freshly downloaded open parent's account,
permId, original orderRef/economics and API client ownership before preparing the
cancel. The exact client/order ID and observed parent commit while SENDING,
then the one-use gate permits a direct synchronous native cancelOrder. A request
receipt remains REQUESTED; native callbacks establish terminal state. Stored
receipts are read idempotently and unknown requests are not automatically resent.

The adapter's existing option read ports now download open/completed API orders
and account-filtered executions using native end markers. Completed callbacks
retain absent API order/client IDs as native zeros. Reconciliation maps original
retained commands and actual unique OPT executions; BAG summaries do not create
leg fills. All native execution/commission callbacks flow through the same raw
journal and financial deduplication, even during overlap recovery downloads.
A current parent lookup also uses these downloads rather than cached trades.

IB Gateway history windows and manual-order visibility remain explicit gaps;
orders/executions/lifecycle completeness stays false until its original source
coverage work is implemented. Position completeness uses the existing exact
Account read. Missing matches never authorize another submission. The existing
IB main-flow check now includes partial BAG fills, one cancel, cleared client
caches, repeated native reads and unchanged unique financial effects in MariaDB.
Local/public option dispatch SQL blocks remain identical.


### IB quote leases, history and contract calendar

The existing IB adapter now supplies `stream_option_quotes` for Runner's owner
lease manager. Each iterator owns its native tickers and cancels only those IDs;
connection/account changes terminate delivery. Snapshots and streams share exact
bid/ask normalization, with independent side receipt times and native live type.

`option_history` reads one bounded native chunk at a time on the same connection,
using query/binding-scoped cursors for intraday bars and historical trade/bid-ask
ticks. Full final-second tick batches survive API page limits. Native completion
ends acquisition only, not archive completeness; coverage remains partial.
`option_calendar` refreshes exact ContractDetails and reports RTH/closed sessions
with native hours/zone revision evidence and unknown broker cutoff reasons.
The existing synthetic IB walkthrough and its MariaDB consumer cover these
ports; no business schema or database migration was required.


### IB native execution corrections

Broker SDK observations can now retain explicit `IB_EXECUTION_ID` revision
metadata alongside the complete delivered ID. Shared's sole conversion boundary
uses the original `.01` identity and native revision number for existing Orders
execution/fee facts. Original observations serialize to the same financial facts.
The same account/order/economic-leg checks apply; no revision can change its
execution family, and this authority requires the IBKR_PERM_ID namespace.

Native recovery chooses the latest version per family rather than adding each
correction's quantity. The existing IB MariaDB walkthrough now records original
and corrected premium/commission, then repeats recovery: one financial fill,
two immutable execution versions and two provisional fee versions remain. Fee
finality and busts still require explicit native evidence; they are not inferred
from a completed order, repeated callback or cleared pending-price flag.


## Product-domain admission and native identity

Risk can call authenticated `POST /broker/options/v1/admission/enforce` with an exact ExecutionTarget. The persisted `broker_account_admission_fence` applies to option-domain writers and cannot be disabled by ordinary callers. Option entry/cancellation retain their own native submission gates, generation checks and Orders/Risk authority. `/admission/status` is option-domain evidence, not a global trading permission.

Every ordinary STK/FUT symbol uses `OrdinaryAccountAuthority`, independently of option account activation, option cash/fee policies, Guardian and option financial tables. It proves the selected broker profile, actual native account, connection, adapter and prepared payload at the native send boundary. Account switching remains a physical broker control shared by both domains. Native order modification/cancellation verifies the real account and asset type; an option order ID or contract cannot enter an ordinary writer.

Account Management → Risk Settings stores optional quantity caps for MNQ futures and QQQ shares per paper account. For IBKR live accounts, only the MNQ futures field applies. A blank field leaves that instrument without a quantity cap. Guarded LIVE MNQ requests still use account-wide native order checks. The Runner reads the selected account's policy again before native send. Each configured cap limits both a new order and the combined native position. Ordinary strategy Risk/EE and broker acceptance also apply. CLOSE requests must prove actual reducing capacity. The Runner writer lock spans quantity checks through native acknowledgement so concurrent strategies cannot consume the same slot. Existing admitted cash/delivery commands keep their durable receipts and unknown-send protection; separation does not authorize replaying them.

When upgrading a deployment with legacy environment limits, record the old quantities before upgrading. For `STRATEGY_POSITION_LIMITS_JSON`, select the paper account for the old `profileId` and enter its `symbols.MNQ` and `symbols.QQQ` values where present. For `BROKER_RUNNER_LIVE_MNQ_MAX_QUANTITY`, enter the value on the corresponding registered IBKR live account. Save each account's policy before resuming entries and remove the retired environment variables.

## Alpaca native lifecycle revisions

Alpaca lifecycle reads and Account snapshots use Runner-owned durable revision
state. The adapter retains the original NTA and matching OPTRD bytes before
interpretation. The same source/activity ID must keep its canonical contract,
kind, broker date, underlying and currency. `executed` establishes the original;
changed economics require an explicit `correct` state and the retained original.
An explicit `canceled` state must match the latest original quantities/cash,
including a canceled matching delivery for exercise/assignment. It produces a
zero economic revision linked to its predecessor. Missing rows and ordinary
changed `executed` observations never imply cancellation/correction.

Account-scoped SQL locking assigns revisions and prevents duplicate versions.
Replayed original proof returns the latest stored revision, including after
Runner/adapter restart, so it cannot revive a canceled activity. Raw evidence
remains in the existing archive. The Local/public SQL lifecycle block includes
`broker_option_lifecycle_account` and `broker_option_lifecycle_revision`.
Existing Account/Orders allocation applies the corrected effect and explicitly
reverses it on cancellation; delivered assets remain REVIEW_ONLY until reviewed.
There is no HTTP endpoint for submitting lifecycle facts or revisions.

The original Account -> Orders HTTP/MariaDB walkthrough now reads native-shaped
Alpaca NTAs through the actual adapter and authenticated Runner route before
using the existing allocation/reversal assertions. IB retains its original
Flex flow. This is fixture verification, not a Paper/Live capability certificate.
Alpaca's common NTA schema lists `executed`, `correct`, `canceled`:
https://github.com/alpacahq/alpaca-docs/blob/master/oas/broker/openapi.yaml
Actual Trading-account revision semantics remain subject to account certification.


## IB Flex account fees and credits

Account snapshots now read CashTransactions from the latest persisted original
Activity Flex statement through the existing account-scoped Flex state port.
The adapter selects explicit Other Fees, Advisor Fees, Client Fees, Commission
Adjustments and Transaction Fees. It requires a unique original transactionID,
matching account, USD and a broker date inside statement coverage. Original cash
amount is negated into fee cash, preserving positive cash credits as negative
fees. Report-local time is not converted into an invented UTC timestamp.

Original XML, complete cash row proof and file/ordinal manifest remain in the
existing archive. tradeID/conid never stand in for a TWS execId. These fees enter
the existing Account ledger as UNALLOCATED; they do not automatically modify a
fill or debit the already observed account cash a second time. Native execution
commissions retain the existing independent Orders path. Missing/invalid sources
and unsupported fee rows produce fee quality reasons; source completeness is
still false. This does not assert that an account fee is an option fee or that
all execution refunds have been reconciled.

The original native IB read flow verifies fee +0.12 / credit -0.02 and raw proof
references. The original Account -> Orders flow imports that same statement,
reopens its durable original, parses the fees and reads the retained unallocated
Account entries through HTTP. No new scenario or database schema was added.

## IB Flex explicit lifecycle reversal

The existing EAE parser recognizes Trades execution detail whose origTradeID
identifies the exact EAE option and, for assignment/exercise, its linked stock
delivery. Both reversing rows must retain account, currency, contract, original
date/price, opposite quantity and opposite proceeds. Expiration has no delivery
row. The archive retains original EAE evidence, statement and reversal proof.
Lifecycle trade IDs are excluded from the TWS execution/commission projection;
an assignment reversal must not become an ordinary option trade bust.

The existing account-locked Flex revision store requires a retained predecessor
with identical lifecycle identity and original economics before accepting zero
economic effect. It preserves report ordering and predecessor links. Missing
report rows cannot cancel activity; an ordinary later EAE row cannot revive a
reversed event. Unsupported/incomplete evidence remains unresolved.

The original IB Account -> Orders allocation/reversal walkthrough now consumes
explicit XML reversal rows instead of a manually normalized zero fixture. It
verifies correction, reversal, restart, old-statement replay and owned-lot
restoration in the existing flow. No schema or public wire change is required.
This locked synthetic layout is not a real-account capability certificate.
IB documents origTradeID/original date/original price in its Trades reference:
https://www.ibkrguides.com/reportingreference/reportguide/tradesfq.htm

### Retained IB Flex report coverage

Account service may call the read-only POST
`/broker/options/v1/lifecycle/flex/coverage` using `FlexCoverageQuery`
(`context`, `from_date`, `to_date`). `BrokerRunnerClient.option_flex_coverage`
returns the strict `FlexCoverage` envelope. The verified account/profile/generation
must match the active IB adapter. The native report-date range is inclusive and
limited to 366 calendar dates; it is not a trading-session calendar.

The result lists processed report dates, each original file hash and its native
generation time, every missing date, and pending statement/cancellation/fee
references. Earlier completed coverage remains visible while newer financial
work is pending. An older incomplete statement does not invalidate dates covered
by a newer complete statement. The coverage hash pins the projection independently
of its read timestamp. Reads do not advance dates, replay financial work, download
statements or submit orders. Lifecycle queries read the same retained archive.
The Account background worker does not schedule statement retrieval or infer
lifecycle ownership from account inventory differences.

`complete` means the requested retained report-date range has no missing dates
or unresolved work. `basis=RETAINED_FLEX_REPORT_DAYS` does not certify broker
history completeness, real-time lifecycle delivery, model data or account
execution capabilities. Certification remains a separate existing gate.

### Local IB Gateway verification (2026-10-11)

The actual local Paper Gateway returned API version 178. An independent read-only
client using the installed adapter wheel discovered and exactly qualified the
original SPY 2026-10-16 600/605 Call legs and read account funds/positions.
The adapter now compares secdef underlyingConId wire text to the qualified
integer identity; standard SMART/SPY economics and exact qualification stay intact.
The original IB Runner/Orders/lifecycle/fee walkthrough passed after the fix.

Live quote requests returned IB error 354 (market data not subscribed), with
delayed data indicated as available. No delayed feed fallback was selected.
Greek input time/model/units and account lifecycle/fee completeness remain
unverified; a Gateway connection does not supply Activity Flex history.
No broker orders or account certification were enabled by this probe.

IB historical error 162 is not always a failed request. The explicit
`HMDS query returned no data` response produces an empty, completed history
page with `coverage=UNAVAILABLE`; it does not invent candles or prices. Other
162 responses, including session conflicts and data permissions, remain errors.
The local leg chart displays “该时段暂无交易数据” after the window is fully read.
Actual Friday verification of SPY 2026-10-16 Call returned zero bars at strike
600 and 81 five-minute bars at strike 770 after the other login session exited.

Paper main-flow verification reads current orders, executions and commission
updates through the existing IB API and subscriptions. Activity Flex is a
separate retrospective source for final statement fees and explicit lifecycle
corrections; it is not a prerequisite for immediate order verification. The
configured Live Flex report is not used as Paper evidence. Unavailable final
fees remain provisional or unknown.

The installed Alpaca adapter also connected to the actual Paper account and
exactly qualified the same two contracts with identical canonical IDs. Its
lifecycle request now uses only the documented OPEXC/OPASN/OPEXP activity types;
the unsupported OPXRC filter caused the real endpoint to reject the entire
account read. After correction, current account/orders and activity reads
returned successfully. OPRA snapshot access remained denied. These read-only
checks do not certify order execution or a complete lifecycle history.

### Historical Activity Flex profile setup

The Flex Web integration is retired. Existing settings can remain on older
profiles. Runtime lifecycle queries use the retained archive, and the local
statement parser accepts only documents matching the verified native account
and its configured archive allowlist. The original setup is recorded below.

An administrator can open Broker Accounts, select the deployment-managed IB
profile, and expand IB Activity Flex settings under Basic settings. Enter the
numeric Query ID, comma-separated native account allowlist, and the Token.
Leaving Token blank preserves it; Clear Flex Token removes it. The password
input is cleared after a successful save and never populated from server data.

The main Gateway forwards PATCH `/runtime/broker-accounts/{profile_id}/flex`
to the existing Runner Flex configuration endpoint with the profile revision
and idempotency key. The existing local credential store and read-only
reader update remain authoritative. Saving only configures the report source;
it does not activate an account, replace the Gateway connection, download a
report, submit an order, or grant lifecycle/account certification.
