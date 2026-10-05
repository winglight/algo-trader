# Option execution facts

`OptionFillRepository` records correlated option leg executions into the existing `order_fills` table. It is an internal Orders component; it does not call a broker, submit orders or accept browser-supplied financial facts.

## Schema and identity

Apply `ATI_OPTIONS_V9_ORDERS_FILLS` from `data/algo_trader.sql`; the public installer carries the same block. Existing rows keep their DOUBLE columns. The four new nullable `DECIMAL(65,12)` columns on each original fill are `quantity_decimal`, `price_decimal`, `commission_decimal` and `price_multiplier_decimal`. Unknown legacy precision is not backfilled from floats. Option rows leave the old financial DOUBLE columns null; legacy float aggregation must not treat them as zero.

`adapter_execution_id = "opt:" + SHA256(JCS([SHA256(JCS([broker, environment, stable_account_id])), full_native_execution_id, canonical_contract_id]))`.

The full native ID is retained, including prefixes and revision suffixes. Account/contract changes produce different keys. Profile and generation changes do not change financial identity. The existing unique `(adapter_id, adapter_execution_id)` remains authoritative.

`option_execution_identity` is immutable revision/provenance history with an FK to the original fill row. `option_fee_revision` records fee revisions independently, including fees that arrive before their execution. It does not create another fill or add contracts. `option_order_account` serializes concurrent financial changes and supplies the durable event sequence; `option_fill_outbox` commits in the same transaction as each new revision.

## Correlation and revision rules

- A fill must match an existing `orders` leg record with `asset_class=US_OPTION`, `sec_type=OPT`, exact stable account target, canonical contract, side and adapter. Its `adapter_metadata.extensions.options_v9` binds `order_group_id`, `leg_id` and `multiplier`.
- Parent BAG summaries, missing leg correlation and synthetic-domain samples cannot create financial fills. Upstream raw inbox processing must retain unmatched facts for later reconciliation. This repository never invents a match by symbol.
- Exact duplicate revisions return the current fill without another financial effect or outbox event. A changed payload under the same revision is a conflict. Higher revisions restate the same row; older arrivals remain in history without replacing the latest projection.
- Attribution is immutable. A native execution or domain fill ID cannot move between orders, groups, legs, contracts or sides. Broker corrections requiring a different identity must be explicit linked native facts, not a silent reassignment.
- A trade bust sets the current exact quantity to zero and retains its original revision evidence. It does not reverse actual commissions without a separate fee revision.
- A missing commission is null. An explicit zero or rebate is preserved. Fee revisions attach to the same financial row even when the fee arrived first; fee order of arrival cannot roll back a newer revision.
- Legacy fill insert/update/reassignment APIs reject `opt:` identities. Read-only legacy rows retain their existing response shape when the new nullable columns are absent.

## Exit writer leases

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

Configure distinct explicit `risk`, `options` and `orders` credentials using `ATI_OPTIONS_SERVICE_TOKENS`. Role is derived from the bearer token, never from a caller role header. Only Risk may claim/renew. With an `orders` credential the application builds a lazy, dedicated Runner client using existing `ORDERS_BROKER_RUNNER_URL` / `BROKER_RUNNER_URL` configuration and closes it during shutdown. The normal Orders service client and startup behavior remain independent. Missing authentication, database storage or Runner guard prevents lease operations. Context is checked before and after each operation; a change after commit rejects the response but retains the durable receipt for recovery.

Current scope covers exact financial persistence and the normal exit-writer lease. Command/group admission, durable raw inbox correlation, owned lots/close allocation, ownership HTTP, emergency takeover with user authorization and the dispatch worker remain O01 work. No broker writer has been activated by these slices. Account ownership remains unavailable until its authoritative Orders implementation is wired.
