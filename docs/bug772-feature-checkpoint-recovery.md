# Registered state-machine recovery (BUG-772 / BUG-777)

## Scope

Reuse the existing `feature.state_machine` checkpoint contract and deployment
`runtime_state_json` slot. No new state table, subscription system, algorithm DSL,
broker selection or account admission rule is introduced.

A live deployment initializes from its existing admitted startup warmup. Its
workflow/version/run/contract identity and source window continuity are retained.
This is not an assertion that a live startup shares a research dataset's origin.
Revised overlap or a missing continuation cursor is rejected, not silently reset.

Computation is staged, then checkpoint, accepted inputs and exact result are saved
as pending under the existing row lock and revision check. A pending result is
restored before reading today's market cache. It still follows current dispatch
and risk guards. Completion cursors advance only after processing is complete.
Ordinary runtime projections cannot replace protected feature state. A later
cursor, changed deployment status/run/version or revision conflict rejects commit.

A generated signal is not evidence of delivery. Stable existing signal/intent IDs
are retained. Unknown sends are queried by command ID and never blindly reposted.
A partial receipt stays pending. A complete receipt uses the existing cumulative
fill reconciler, restores local order/route attribution and preserves already
applied cooldowns before recording local effects complete. Normal submission
persists the same cumulative-fill marker, so a crash before the completion event
does not double quantity on restart. EXIT normalization matches normal dispatch.
This is not an exactly-once delivery guarantee.

## Verification

26 offline unittest cases cover repository row-lock/CAS behavior with a simulated
transactional session, pending-result recovery, lost responses, current risk
refusal, incomplete receipts, normal/recovery crashes, cumulative fills and EXIT
recovery. These are not a real MariaDB concurrency test.

`test_feature_state_mariadb.py` separately runs the production repository method
and SDK session against disposable MariaDB 11.4/InnoDB. Four opt-in cases verify
competing row-lock/CAS writers, durable pending input/result and completion-clock
JSON, a server SQL failure after UPDATE rolling back the whole transaction, and
loss of the response after a real COMMIT. A fresh repository reads the committed
revision; retrying the old revision is rejected. Changed run/version/status and
advanced completion clocks remain fenced, and unrelated risk projections survive.
Only deployment joins and notifications are replaced in this narrow DB fixture;
it does not dispatch a signal, connect to a broker, or prove exactly-once delivery.
The existing offline service tests cover the dispatch control flow separately.

```sh
ATI_AI_TEST_DB_CONTAINER=<disposable-mariadb-container> \
  python -m pytest -q tests/test_feature_state_mariadb.py
```

The shared fixture creates and drops a random database inside the explicitly
selected test container. Without that opt-in, these four tests skip.

The real `runtime_compute` wrapper and extracted production service method run the
executable multi-timeframe graph from raw source inputs, with actual ATR/SMA/EMA,
daily EMA and backward ASOF. Every emitted feature row across 600 main bars matches
the historical SDK engine: 300-bar startup, subsequent 73-bar increments and JSON
checkpoint restoration. Tests verify per-node 5m/1d ownership, duplicate state
stability, revision rejection, and whole-graph failure preserving both supplied
state and durable state. Period identifiers are explicitly synthetic test metadata.
No market order or deployment is performed by these tests.

Run against the matching SDK candidate containing registered programs, per-node
replay clocks, context propagation and whole-graph staged commit:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=../ati-shared-sdk/src \
  python -m unittest discover -s tests -p 'test_*recovery.py'
python -m unittest discover -s tests -p 'test_mtf_owner_parity.py'
```

Focused full set: `test_feature_state_commit`, `test_signal_recovery`,
`test_live_registered_checkpoint`, `test_service_feature_recovery`,
`test_service_signal_recovery`, and `test_mtf_owner_parity`.

## SDK deployment dependency

`packages/ati-shared-sdk` is a sibling-source symlink. Compose supplies
`../../ati-shared-sdk` as a named build context and read-only runtime volume;
strategy-spec-service's Dockerfile copies that context and prioritizes its source
on `PYTHONPATH`. Updating this repository alone does not prove the running SDK is
updated. Coordinate the reviewed SDK revision first. Production calendar/source
metadata and full repository CI remain separate acceptance checks.
