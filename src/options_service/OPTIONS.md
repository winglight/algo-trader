# Local options orchestration

The independent service owns local baskets, immutable confirmed plans, manual
single-round grants and durable opening work. It uses Shared SDK contracts and
HTTP clients. It does not import Account, Market, Risk or Orders implementations,
write their tables, send broker orders or author normal exits.

Run the application factory with
`uvicorn src.options_service.bootstrap:create_runtime --factory` after installing
the `ATI_OPTIONS_V9_LOCAL_ORCHESTRATION` block from `data/algo_trader.sql`.
The Public installer SQL contains the identical block. Runtime requires the
existing `MARIADB_URL`, `REDIS_URL`, `JWT_SECRET` and an `options` credential in
`ATI_OPTIONS_SERVICE_TOKENS`. Private Risk, Orders and Runner endpoints resolve
through service discovery. This change does not deploy or enable a live account.

The API verifies existing Local user JWTs and scopes each basket to its original
user and explicit execution target. Writes require `Idempotency-Key`; mutation
requests carry `expected_version`. A reused command with changed input is a
conflict. Basket revision conflicts return HTTP 409.

|Endpoint|Input / behavior|
|---|---|
|POST `/options-api/v1/baskets`|`basket_id`, complete `execution_target`; create DRAFT|
|GET `/options-api/v1/baskets/{id}`|Current resource version, status and confirmed plan|
|POST `/{id}/plans/preview` under the baskets prefix|`expected_version`, strict `OptionExecutionSpec`; retain independent Risk/Account/Market review, no reservation or order|
|POST `/{id}/plans/confirm`|`expected_version`, `review_id`, `review_hash`; enforce server preview expiry and save immutable PlanVersion; authenticated user, confirmation time and quote evidence are server derived|
|POST `/{id}/start`|Frozen `StartBasket`; return 202 with unique PREPARING round|
|GET `/options-api/v1/rounds/{id}`|User-scoped durable entry/grant/preparation/intake/protection projection|
|POST `/options-api/v1/rounds/{id}/cancel`|Complete `context`, round `expected_version`, audit `reason`; persist the authenticated user intent, return 202|
|POST `/options-api/v1/rounds/{id}/close`|`context`, round `expected_version`, audit `reason`, `expected_protection_version`, optional `requested_groups`; Guardian USER exit request|
|POST `/options-api/v1/rounds/{id}/tighten`|Same scope/audit/versions plus `new_stop_value`; Risk enforces that the effective stop cannot decrease|
|POST `/options-api/v1/rounds/{id}/reprice`|`context`, round `expected_version`, audit `reason`, `group_id`, `expected_group_version`, `new_signed_limit`, `quote_snapshot_hash`; only this round's OPEN/CLOSE groups|
|POST `/options-api/v1/rounds/{id}/emergency-close`|`context`, round `expected_version`, audit `reason`, `expected_writer_version`, explicit `confirmed: true`; persist user-authorized Orders takeover|
|GET `/options-api/v1/rounds/{id}/writer`|Current Orders writer lease/version and latest emergency status, scoped to the frozen round and authenticated owner|
|GET `/options-api/v1/controls/{id}`|User-scoped retained request, authenticated audit, phase, backend evidence/result and error codes|

Start is manual even when a plan requests DAILY_FIRST_APPROVED; automated first
round authorization is a separate remaining workflow. Each explicit start claims
one manual grant under the basket lock. Confirming creates no orders. Start
enforces the current New York trading date, plan window, daily/total round limits
and one unresolved round per basket. Replay returns the original round receipt.

The durable round row is the opening work queue. The worker restores the exact
entry IDs after restart, calls Risk prepare, persists the full verified preparation
before Orders intake, and resumes intake using the same frozen command. A lost
response retains PREPARING/OPEN_REQUESTED and the active basket slot. It never
automatically creates a replacement native order. Orders' existing worker owns
claim and dispatch; Guardian owns protection and every normal exit.

The preparation outcome API returns the original PREPARED receipt or a permanent
REJECTED/CANCELED fence for this exact request/round. Risk stores that fence under
the same account lock as reservation/preparation; its prepare transaction checks
the fence before committing. Explicit rejection ends the Local attempt as BLOCKED
and releases only its local round count/slot. Transport errors remain pending.
An unprepared cancellation ends as CANCELED. If Risk had already prepared (even
when the response was lost), cancellation recovers that receipt and persists a
Guardian USER close request with stable command/version before sending it.
Only explicit version rejection permits refreshing its internal Risk version;
uncertain responses replay the original request. Guardian cancels still-active
openings on an exit intent or entry deadline, then uses ordinary terminal evidence
and owned-lot protection. Local never classifies prepared exposure as absent.

Round mutations use persisted resource versions as well as state CAS, preventing
a stale worker from overwriting a concurrent user cancellation. A terminal proof
of no Orders intake or only NOT_SENT groups refunds the pending daily/total round
count; broker-sent rounds keep their count. There is no automatic restart.

The worker projects Guardian states into the same round. CLOSED requires its
retained terminal reconciliation and no active close group, then the Local
transaction clears the active basket slot and returns the basket to READY.
It does not release Risk reservations itself or infer closure from zero positions.
One unavailable round is retained with an explicit error code while other baskets
continue. Current confirmations and grants cannot be edited in place.

User controls have a separate durable queue and immutable acceptance receipts.
All three return 202 with a control status URL. A SUCCEEDED close/reprice control
means the intent was accepted; the round/Orders status carries actual completion.
Round CAS prevents stale user changes, while backend protection/group CAS uses the
user's explicit observed version without automatically refreshing it. Replays
return the original acceptance even after the group changes. Known version/policy
rejections appear as FAILED; unavailable or uncertain responses retain the exact
backend request and command IDs for recovery.

OPEN repricing first persists Orders' cancellation receipt, waits for terminal
group status, then asks Risk to independently reconcile and reassess the remaining
quantity and reservation. The full COMMITTED successor preparation is saved before
Orders intake; a restart resumes the same successor. User cancellation prevents
further opening. CLOSE repricing is forwarded through Risk; Guardian owns its
terminal reconciliation and successor. Local never supplies positions, leases,
replacement quantities or native send authorization.

Emergency takeover requires explicit confirmation and the observed Orders writer
version. Local rejects an unexpired Guardian lease before accepting the command;
Orders independently rechecks expiry and version under its own lock. Local records
the authenticated subject, a stable confirmation ID and database confirmation time
with the exact backend command. This entry uses the retained preparation and
Orders ports, so it does not require a live Risk response. Orders retains sole
emergency dispatch authority, reconciles any inherited close before sending the
remaining exit, and reports ACTIVE/CLOSED through the writer endpoint. Guardian
resumes reservation release after the existing emergency terminal proof. The
control receipt records acceptance; the emergency/round states record completion.

The existing HTTP/MariaDB Guardian main flow now creates, previews, confirms and
starts its ordinary successful round through this API, reconstructs the Local
service, consumes the work queue, then verifies the original open/close and
reservation release plus Local CLOSED/READY. Broker and account certification
inputs remain explicit fixtures, not live certification.

Remaining L01 work includes signed imports and review/accept, standalone proposal
generation, daily-first authorization and event delivery. Compose/registry publication and
UI are handled in their original REL01/F02 work packages.
