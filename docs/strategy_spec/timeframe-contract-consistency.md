# Workflow interval and decision-clock contract

## Scope and baseline

This repair aligns SDK workflow execution, Cloud-exported StrategySpec decision clocks, and Local Runtime reconstruction. It is independent of the upstream R02 prompt/intent repair.

Audited repository revisions:
- SDK: `03c96fcb415eb76302d4e2300df7db64018f4245`
- Local Runtime: `4a9bf9017afaf346d5cb2fc0cb13ffe89974cb3e`
- Cloud: `113308f650578124e34efd6f0ee23dfdd04dc9e0`

## Separate contracts

1. A bar interval identifies the duration of each bar: `5m`, `1h`, `1d`.
2. A lookback/duration controls how much history to request: `300 bars` is valid here and never a bar interval.
3. A primary timeframe is the explicitly selected decision clock. Detail/context source order does not choose the decision clock.

`normalize_workflow_timeframe_token` is the canonical syntax parser. Examples: `5 minutes` and `bar_5m` become `5m`, `daily` becomes `1d`, `60min` remains `60m`. Equivalent elapsed durations such as `60m` and `1h` are not silently assigned the same subscription identity.

The fixed-bar runtime uses `require_fixed_bar_timeframe_seconds`: positive seconds, minutes, hours, days and weeks. Unknown values, placeholders and zero intervals fail clearly. It never falls back to five minutes. `1M` and `BAR_1M` mean a calendar month and canonicalize to `1mo`; they are rejected by fixed-bar runtime until calendar-aware execution is available. They are never interpreted as minutes or silently executed as fixed 30-day months. The market-data parser retains its legacy `1y` syntax; that is not a claim that fixed-bar strategy execution supports years. Provider/session/calendar capabilities remain separate gates.

## Primary propagation and older definitions

New StrategySpec exports include optional top-level `primaryTimeframe`, copied from the validated Cloud workflow's primary decision clock. Local Runtime verifies that it names an available bar subscription. It must not choose the first or last source merely because of array order.

For older packages without this field, Local Runtime accepts an explicit manifest `universeSpec.primaryTimeframe`, an unambiguous subscription `metadata.source=execution_profile` or `metadata.role/sourceRole=decision_clock`, or the sole available bar timeframe. Existing unambiguous definitions need no migration. Ambiguous older multi-timeframe packages require an explicit primary selection and re-export; automatically rewriting a signed package would invent semantics and is not performed.

Runtime reconstruction supplies detail subscriptions through `dataSubscriptionSpec`, not the legacy ExecutionProfile primary-sync mutation. This preserves all context/detail sources even when stale `execution_profile` metadata exists. Transport identifiers, topic/cache keys and snapshot lookups use canonical tokens. The signed source document is not mutated by normalization.

## Hash compatibility and mixed versions

Absent `primaryTimeframe` is excluded from canonical hash serialization, so older package hashes remain unchanged. Cross-version old/new model checks covered canonical `5m`, alias `5 minutes`, and month `1M` payloads. Presence of the new field is intentional signed semantic content and changes the hash.

An old SDK that ignores unknown `primaryTimeframe` will compute a different hash for a new package. Treat that rejection as an SDK/consumer version mismatch and upgrade the consumer; never bypass or weaken the package hash check. Old code cannot acquire the new field semantics without being updated.

Recommended release order, requiring separate operational approval:
1. Upgrade the SDK used by all readers/consumers and the Local Runtime consumer implementation together, while Cloud continues exporting existing definitions.
2. Verify that old package hashes still validate and the consumer preserves an explicit 1h primary with a 5m detail source in either source order.
3. Upgrade Cloud to the same SDK contract and enable exports with `primaryTimeframe`.
4. Verify a new version's hash and explicit primary end to end. Preserve pinned older versions; do not auto-migrate or restart active deployments.

Mixed consumer fleets must not receive new primary-bearing package versions until upgraded. A package created by the new exporter should fail closed on an old consumer rather than executing with a guessed clock.

## Verification

- New SDK interval/envelope contract tests and direct-import Local Runtime tests pass (22 SDK plus 12 Local Runtime).
- Full SDK final: 1082 passed, 36 failed. The unchanged baseline: 1060 passed, the same 36 failed. Exact failing tests are recorded in `timeframe-contract-verification.json`.
- Existing Local Runtime timeframe/subscription/history selection: 46 passed, one existing runtime-history-limit assertion failed; the baseline has the identical result, recorded in the companion JSON. 95 unrelated cases were deselected.
- Independent review found and rechecked fixes for the legacy profile mutation and snapshot alias fallbacks. The reviewer directly imported the real Local Runtime module and ran all 34 new contract cases.
- No service process, broker connection, actual trade, paid research execution, deployment or production verification was performed. These are code/contract tests, not a live-execution certification.
