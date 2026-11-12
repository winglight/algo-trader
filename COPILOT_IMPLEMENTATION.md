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

1. Complete installer mandatory setup and shared settings component contract. Provider v2 encrypted-key migration, revision/CAS and removal of SPEC settings writes are implemented; migration occurs on successful settings save and retains the legacy record.
2. Finish independent product authorization across Options REST/MCP/native service, WS and workers, including recovery rules and trust-key installation/rotation. Cloud issuance, SDK verification, lease persistence and Copilot internal-inference enforcement are implemented; existing Options entry points are not yet uniformly protected by this new policy.
3. Dynamic operation registry, operation consent ceilings, full business coverage inventory, and real MCP tool-list change notifications.
4. Complete authenticated Codex/Claude session PoC, Agent session v2, durable native mapping/events/approval handling, reverse WSS and writer ownership. Codex process transport exists with synthetic native protocol tests; the installed connector still uses tools-off inference and has not been switched to v2.
5. Optional Copilot service, same-MariaDB migrations, conversation/history/context, reliable event outbox, desktop/mobile interface and structured cards.
6. Connect the implemented Copilot-owned generation/validation/bounded-repair engine to persistent versions and the user interface, then implement native SPEC adoption integration. The engine and authenticated core AI client are implemented; they are not yet exposed through a complete Copilot service.
7. Event-driven order/position assessments and optional required gate; Options rich Copilot adapter; Agent-owned task UI and optional Studio MCP interaction.
8. Complete deployment matrix, failure injection, migration/rollback, container build and release validation.

No production deployment or trading execution has been performed. Cross-repository consumers require compatible versions; new Options inference requires the updated backend.


## 2026-11-12 updates

| Repository | Commit | Independent task |
| --- | --- | --- |
| algo-trader | 639e7d08 | Encrypted v2 migration with optimistic concurrency and legacy retention. |
| frontend | 4f38751 | Settings save carries the read configuration revision. |
| ati-options | f97dbfb | Options settings save carries the same revision. |
| ati-shared-sdk | a2fc744 | Ed25519 optional-product verification, expiry and binding checks; retain grants from Cloud lease responses. |
| cloud, branch feat/trade-copilot-products | 21f83e4d | Product certificates issued/renewed with actual installation and Cloud binding. |
| cloud, same branch | dab97dcf | Invalid optional signer does not break core runtime leases. |
| ati-shared-sdk | 2179ae2 | Separate Copilot internal service identity. |
| algo-trader | 5c2adf12 | Retire direct settings writes in optional SPEC service. |
| algo-trader | a4e22975 | Require Copilot service credential and valid signed product binding for internal inference. |
| algo-trader | b05bed6f | Copilot-owned native workflow generation, SDK validation, bounded repair, artifact hash, and core inference client. |
| algo-trader | be838c77 | Real MariaDB encrypted migration and competing-writer verification. |
| ati-worker-orchestrator | 46f7aa8 | Bidirectional Codex App Server process transport, approval correlation and unknown outcomes. |
| ati-worker-orchestrator | b7644a6 | Reject malformed native frames, avoid stale approval replies and hanging event readers. |

New verification: 14 Provider regression tests; 11 core authorization/generation/storage tests; 1 real MariaDB test (isolated database created and removed); 7 SDK grant/unbind tests; 3 Cloud certificate tests; 2 Codex transport tests; existing Claude batch adapter tests. Trading frontend typecheck/modal test and Options build/settings interaction checks passed. Counts overlap where suites were combined and are not a total unique-test count.

The existing Cloud runtime-renewal test suite currently fails at its login setup with HTTP 403 before exercising renewal; it has not been marked passing. The new Cloud certificate tests isolate the principal dependency while exercising actual lease issuance and renewal. No production login policy was weakened for testing.

Production signing configuration uses ATI_PRODUCT_GRANT_SIGNING_KEY (base64url raw Ed25519 private key) and ATI_PRODUCT_GRANT_KEY_ID in Cloud. Local verification uses pinned ATI_PRODUCT_GRANT_PUBLIC_KEYS (keyId to base64url raw public key). No private key is generated, installed or committed by these changes. Missing/invalid configuration fails closed for optional-product rights. Cloud changes remain on their required feature branch; no merge or production deployment has been performed.

Native transport references were checked against official OpenAI Docs. The Codex transport tests use a synthetic subprocess and do not prove authenticated model access, a desktop chat attachment, complete native tool coverage, or end-to-end Agent v2 readiness. No active Agent container was present during this verification.
