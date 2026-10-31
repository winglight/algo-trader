# BUG-497: account-independent fee-review requests

## Scope and authorization

Options retains its existing authenticated local-user and basket-subject checks.
The bundled login issues the configured local administrator's credential; private
Orders fee routes still accept only the Options service identity. No new role,
review approval, broker choice, account default, or PAPER/LIVE gate is added.

Pending-fee review is a pool of **unattributed** fees, not proof that each fee
already belongs to the basket. The selected economic `fill_id` resolves the
retained order-group/fill ledger whose pool the operator reviews. Both original
command and fill hashes are checked. No current Runner connection is consulted.
Allocation validates original fee hash, same retained financial ledger, actual
fill, target basket, expected revision and explicit reason. Projection remains
provisional and uses the original fee amount; financial history is not relabeled.

The UI always supplies its already-selected fill. MCP's generated query schema
also exposes `fill_id`. Old requests without it return an empty page if no actual
execution exists, or use the one unambiguous historical ledger. Multiple ledgers
return `ACCOUNT_FEE_FILL_REQUIRED`; no current/first ledger is silently selected.
Cursors remain local to the economic fill's resolved ledger. Changing fill starts
at cursor zero; never carry a cursor to another fill's ledger.

## SDK compatibility and coordinated release

Requires the companion ati-shared-sdk fee-allocation/orders-client change.
New business request schemas contain no connection metadata. Redundant legacy
`context` input is discarded and cannot affect routing. Immutable old allocation
receipts use a separate `LegacyFeeAllocationRequest` format, preserving original
serialized content/hash. Replay compares normalized business fields only after
original receipt hash and ledger checks; financial allocation evidence still
compares exact legacy request bytes/values.

Update SDK, Options, Orders and the fee-review UI together. An old SDK client
expecting a context-bearing response is not a supported mixed-version rollout.
This document and these commits do **not** authorize a deployment.

## Idempotency and schema

Options derives command ID from basket, authenticated subject and user key.
The new `option_fee_review_command` metadata table serializes that business
command across historical ledgers; it does not select or authorize an account.
Account financial lock remains first, command metadata lock second. Existing
receipts are searched by command ID even when the new guard table is empty.
Only exact business request plus original ledger match can replay a receipt;
a changed request gets a generic idempotency conflict, never another receipt.
The SDK does not retry an unknown write response automatically.

Orders lifespan is unchanged. After existing authorization, fee query/allocation
lazily initializes only fee-review metadata using singleflight and caches success.
It first reads actual schema: missing original Options fee storage gives an explicit
fee-specific 503, without DDL or blocking unrelated Orders startup. CREATE/ADD INDEX
cover old installations; a DDL error triggers schema readback before any retry.
Unknown success is recognized, actual failure remains 503, and cancellation propagates.
Canonical fresh schema and upgrade SQL contain the same operations;
`install_options_schema.schema_statements` discovers them in the existing
`ATI_OPTIONS_V9_ORDERS_CONSUMER` block. First authorized read may perform additive
metadata initialization; this is code behavior, not a DDL action performed here.

No migration or DDL was executed against a deployed database. New table contains
only command ID and request hash; existing financial receipts are not rewritten.

## Verification and limits

- 21 focused tests passed: real Options app HTTP, real SDK Orders client and real
  Orders fee router/service; new/null basket, historical ledgers, pagination,
  ownership/auth, hash/CAS/native-reference rejection, original receipt replay,
  empty-guard upgrade replay, cross-ledger idempotency, schema registration,
  legacy input ignoring, response scope binding and no unknown-write retries.
- 48 existing local MCP and optional basket-binding observation tests passed.
- TypeScript fee-review syntax transpilation passed (not full UI/browser QA).
- SQLite test bookkeeping executes scope SQL and receipt writes; MariaDB syntax
  is translated. Collector financial projection and fill-view authority are mocked.
  This is not proof of MariaDB lock/isolation or real financial projection behavior.
- Added opt-in MariaDB cross-ledger concurrency test. Skipped here: no explicitly
  isolated `ATI_OPTIONS_TEST_DB_URL`, Docker or MariaDB executable was available.
- Full packaged-service boundary suite initially blocked by partial source
  materialization (11 missing Dockerfile/service failures, 9 passed); source fetch
  and rerun tracked in the PR. No full-suite pass is claimed here.
- Cloud current main `cadcf3b110382e18dfc6d68dcface077dc7096ca`: repository code search
  for fee_allocation/PendingFeeQuery/FeeAllocationRequest/pending_fees found only
  documentation, no direct code consumers. Search index at preceding 0b86725;
  compare to current main changes only six BUG-496 frontend/docs files.
  Cloud full test suite was not run.

### Version matrix

| Trading | SDK | Fee review |
| --- | --- | --- |
| old c7b6d7b | old 9b708a30 | null-context bug reproduced in real HTTP; legacy context only works |
| patched | patched | focused HTTP and retained-receipt tests pass |
| old | patched | unsupported: old Orders still dereferences request/query.context |
| patched | old | unsupported: old SDK requires context and rejects new fill_id |

Both PRs are a synchronized dependency set, not individually deployable fixes.
Existing on-disk receipts are backward-readable by the patched pair; this is not
wire-level backward compatibility with an old running consumer. Verify installed
SDK revision/digest in both Options and Orders before enabling the updated pair.
