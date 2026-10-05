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

Current scope is the exact financial persistence boundary. The command/group admission journal, durable raw inbox correlation, owned lots/close allocation, writer leases, service HTTP endpoints and dispatch worker are subsequent O01 work. No broker writer has been activated by this slice. Account ownership must remain unavailable until its authoritative Orders implementation is wired.
