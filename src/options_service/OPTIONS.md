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

The worker projects Guardian states into the same round. CLOSED requires its
retained terminal reconciliation and no active close group, then the Local
transaction clears the active basket slot and returns the basket to READY.
It does not release Risk reservations itself or infer closure from zero positions.
One unavailable round is retained with an explicit error code while other baskets
continue. Current confirmations and grants cannot be edited in place.

The existing HTTP/MariaDB Guardian main flow now creates, previews, confirms and
starts its ordinary successful round through this API, reconstructs the Local
service, consumes the work queue, then verifies the original open/close and
reservation release plus Local CLOSED/READY. Broker and account certification
inputs remain explicit fixtures, not live certification.

Remaining L01 work includes signed imports and review/accept, standalone proposal
generation, explicit preparation rejection/cancellation recovery, daily-first
authorization, user controls and event delivery. Compose/registry publication and
UI are handled in their original REL01/F02 work packages.
