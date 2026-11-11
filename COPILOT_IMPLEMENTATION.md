# Trade Copilot implementation progress

Development baseline: 2026-11-11 detailed design and development plan in the workspace's `ATI-private/algo-trader/docs/trade_copilot/` directory.

The full development plan is **in progress**. The commits below complete individual foundation tasks; they do not constitute a complete Copilot release.

## Completed tasks

| Repository | Commit | Delivered behavior |
| --- | --- | --- |
| algo-trader | 774c6d4d | Extract core AI provider package; backend owns settings routes; legacy browser settings resolve locally without SPEC discovery; internal inference requires Options service identity. Existing encrypted config key/derivation preserved. |
| ati-options | 57578b2 | Resolve core `api` service for inference and authenticate using the Options service credential. |
| algo-trader-ib | 1013066 | Mount private installed Agent socket into backend; retain legacy SPEC socket compatibility. |
| frontend | 9514867 | Use core Provider endpoints; remove delete/disable UI for required Provider. |
| ati-options | e05d39f | Align settings endpoint and installed Agent address; require enabled Provider. |
| algo-trader | 6cf99cfb | Add ATI_MCP_ENABLED switch; disable RPC/discovery/new OAuth issuance while preserving owner grant management; filter advertised scopes when Options is disabled. |
| algo-trader-ib | e203981 | Document MCP deployment switch in installer environment template. |
| algo-trader | cef8c53f | Separate saved Provider configuration state from socket availability. |
| frontend | 5ecd4c3 | Preserve saved endpoints; display offline installed Agent separately from saved configuration. |

## Verification completed

- MCP/OAuth and automation: 278 tests passed.
- Core Provider, SPEC proxy and backend DB configuration: 11 tests passed.
- Provider inference and internal boundary: 12 tests passed, including real temporary Unix socket checks.
- Options algorithm/advice: 15 tests passed.
- Agent installer and Compose isolation: 28 tests passed.
- Trading frontend TypeScript checks and Provider modal interaction test passed.
- Options frontend production build and terminal research/settings interaction test passed.

An additional existing Broker boundary suite failed two assertions in `test_native_provider_boundary.py` (`account_service` and `application` naming checks). Those Broker source files were not changed by this work; these failures remain unresolved.

## Remaining development

1. Complete Provider v2 revision/CAS migration, single management implementation, installer mandatory setup and shared settings component contract. Current compatibility config key remains v1 intentionally; no re-key migration has been run.
2. Cloud-issued independent Options/Copilot product grants, signing/verifying, rotation, binding revision and recovery rules across all entry points. Current MCP filtering only covers deployment flags, not the planned product authorization.
3. Dynamic operation registry, operation consent ceilings, full business coverage inventory, and real MCP tool-list change notifications.
4. Original Codex/Claude session PoC, Agent session v2, durable native mapping/events/approval handling, reverse WSS and writer ownership. Existing bridge remains tools-off inference only.
5. Optional Copilot service, same-MariaDB migrations, conversation/history/context, reliable event outbox, desktop/mobile interface and structured cards.
6. Copilot-owned strategy generation/validation/repair/versioning and native SPEC adoption integration.
7. Event-driven order/position assessments and optional required gate; Options rich Copilot adapter; Agent-owned task UI and optional Studio MCP interaction.
8. Complete deployment matrix, failure injection, migration/rollback, container build and release validation.

No production deployment or trading execution has been performed. Cross-repository consumers require compatible versions; new Options inference requires the updated backend.
