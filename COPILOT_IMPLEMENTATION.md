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
2. Finish trust-key installation/rotation and the full deployment/revocation matrix. Options native REST/MCP and new-entry worker stages now enforce signed product rights, preserve retained recovery controls, and use the shared binding; rich Options Copilot requires both products.
3. Extend business tool coverage and produce the full coverage inventory. A versioned operation registry, consent ceilings with immutable legacy baseline, dynamic product filtering and push-driven tool-list change notifications are implemented.
4. Complete authenticated Codex/Claude session PoC, Agent session v2, durable native mapping/events/approval handling, reverse WSS and writer ownership. Codex process transport exists with synthetic native protocol tests; the installed connector still uses tools-off inference and has not been switched to v2.
5. Extend the implemented optional Copilot service with native business context/evidence, rich assessment cards and complete Agent interaction. Same-MariaDB conversations/jobs/events, SSE recovery, desktop/mobile entry, candidate revisions and native adoption are implemented.
6. Complete broader strategy research/context coverage and release validation. Copilot now owns generation, SDK validation/repair, native SPEC compilation, immutable candidate versions and explicit adoption through the native SPEC service; no generation service or Studio dependency is used.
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

## Further verified development (2026-11-12)

| Repository | Commit | Delivered independent task |
| --- | --- | --- |
| algo-trader | b70012a1 | Optional persistent Copilot process, same-database durable jobs/outbox, authenticated same-origin proxy and resumable SSE. |
| frontend | 335ff72 / merged 7dcf0ea | Desktop/mobile conversations, stable request recovery, context entry and push-only refresh. |
| ati-options | 5371442 | Options entry to the same Copilot conversation. |
| algo-trader | c08c95eb | Resolve the frontend submodule merge, retaining both Copilot and incoming order display fixes. |
| ati-shared-sdk | 123935b, 3ce92e4, ab99075 | Shared current product admission, narrow financial recovery classification and fresh authorization reads. |
| ati-options | be53b7c, e0593a4 | Repair a stale runtime test fixture and enforce products at native API/MCP/new-entry worker boundaries. |
| algo-trader | 3c0ac51d | Dual-product Options Copilot admission and authenticated stream deadlines. |
| algo-trader | 898f0601 | Freeze exact operation contracts at consent; refuse new/expanded operations under old grants; dynamic catalog and MCP notifications. |
| algo-trader | f350fafd | Compile Copilot workflows into native SPEC using shared deterministic contracts. |
| algo-trader | fbf16849 | Immutable candidate revisions, optimistic concurrency, local validation and diffs. |
| algo-trader | 1b985c87 | Explicit adoption through idempotent native SPEC imports, including recovery after native commit and lost response. |
| frontend | 66a509c | Candidate editor/review, version selection and explicit adoption confirmation with retained in-flight receipts. |
| algo-trader | 713f078e, bff5cf66 | Fresh product admission and on-demand candidate detail/capability projection. |

Verification: Options unit suite 754 passed (32 integration tests excluded); Gateway/OAuth/operation/notification regression 339 passed; subsequent authorization freshness regression 273 passed. Real MariaDB Copilot/native adoption/proxy checks 5 passed: competing candidate writers, repeat migration, immutable history, scoped rights, SSE reconnect, actual native SPEC import, lost-receipt recovery and HTTP generation-to-adoption. Native import assertions confirm one package/version and zero deployments. Compiler/native-client/local-user import unit checks 16 passed. Candidate/conversation interaction tests and frontend production build passed. These counts overlap and are not a unique combined test total.

MCP notification semantics were checked against the official 2025-03-26 transport/tool specifications: https://modelcontextprotocol.io/specification/2025-03-26/basic/transports and https://modelcontextprotocol.io/specification/2025-03-26/server/tools. Notification capability is advertised only when the existing backend push hub is present; legacy 2024 HTTP+SSE is not claimed.

Only isolated test databases and synthetic workflow fixtures were used for import tests. No trading deployment, order, production service deployment or repository push was performed. No configured `.agent.env` was present in the public installation repository; real authenticated Agent session verification remains outstanding.

## Verified native-context and Agent v2 development (2026-11-12)

- `a79bbb5e` captures frozen native Market Data/news/order/Options valuation evidence, preserving clocks and gaps, verifying citations and persisting before inference. Real MariaDB context tests passed, including invalid citations, owner isolation and retained history after revocation.
- Frontend `a3d8e75` adds evidence inspection and tab-scoped exact-request recovery; `3622ec3` and Options `549376c` embed the same conversation in Options with genuine order/selection context, trusted Escape handoff and focus restoration. Both frontend builds and relevant DOM tests passed.
- SDK `ca93319` and Cloud `3cd5e955` implement domain-separated, target/challenge/owner/generation-bound device certificates. The Cloud branch is `feat/trade-copilot-products`; no Cloud merge or deployment was performed by this work. Existing incoming main changes were fast-forwarded into that feature branch, preserving them.
- Worker `3034541`, `0900ddf`, `1bc4e26`, `6a694dc` add durable native mappings, no-replay command receipts, writer fencing, single-use/process-bound approvals, native model identity, explicit plan mode and private Unix/outbound WSS transport. Worker regression: 114 passed. The standalone protocol journal is Agent transport state, not a Copilot business database or scheduler.
- Core `323f0cf3`, `55233d79`, `dbb6319f` owns Agent mappings/commands/visible events in the same MariaDB, authenticated local-user API, exact selected-device identity, core push delivery, and transport reconnect. Real Unix/MariaDB and TLS WSS integration passed; the WSS test preserves native identity, replays an offline tail and invokes one turn after reconnect. Local control currently requires the native local administrator role; the MCP gateway remains independent.
- Frontend `73f659d`, `648258c` hosts actual native messages/tools/approval/input, keeps uncertain request bodies and IDs across closing/reloading, passes bounded page references as untrusted references, and lets a saved next-turn draft select actual native planning. Production build and interaction tests passed. No reasoning items are displayed or persisted in the core mirror.
- Public installer `a78663f`, `e2bd4f7` packages the independent native runtime; installer suite 28 passed. The isolated Codex image `ati-local-agent:codex-arm64-54c6dcf93b2e1ca5` built successfully. It contains client source `6a694dc77650` and Codex CLI 0.160.0.
- Worker `2f1285a` records an authenticated test through the packaged durable runtime: native session `01a1cdac-3e1d-74a2-a442-2a513f52fd38`, actual model `gpt-6.1-sol`, all checks passed (multi-turn, actual shell result, approval, structured input, interrupt, same native ID and memory after process restart). Only synthetic fixtures and one read-only auth-file mount were used; the temporary native home was removed.
- The next MCP batch adds 32 exact native business tools covering cached market/news, current positions/funds, order intent/exit/cancel/stop controls, native risk rules and Copilot generation/candidate/evidence/adoption. OAuth/business/operation regression: 285 passed. New tools do not enter the immutable legacy consent ceiling; Copilot discovery and calls recheck installation and signed rights. Native refusals and incomplete account data stay explicit.

Still outstanding: complete the coverage inventory and remaining native business coverage; authenticated Claude capability verification; full selected-device/settings/installation/revocation matrix; event-driven assessment and OFF/ADVISORY/REQUIRED native gate; final deployment/container/rollback validation. Existing desktop-chat attachment and an Agent-owned scheduler are not verified capabilities and are not advertised. No Copilot scheduler was added. No persistent Agent, production service or trading deployment/order was started.

## Claude adapter and merge verification (2026-11-12)

- The frontend submodule conflict was resolved in `c08c95eb`, preserving the merged Copilot frontend and incoming order display changes. All workspace repositories were checked again: no unmerged index entries or active merge remain.
- Worker `d33b2b1` adds one native Claude SDK actor per owned conversation, exact-session resume, single-use approval and original-question input mapping. A requested UUID is kept separate from a native-confirmed session ID; SDK connect/disconnect remain in one actor task. Worker regression: **117 passed** with the shared SDK/source paths configured.
- Core `bc5a839a` records prepared Claude sessions and confirms native identity only from their owned device. Three actual MariaDB/Unix/TLS-WSS integration tests passed, including deferred identity, mismatched ID refusal, device isolation, writer fencing and reconnect recovery.
- Frontend `96b9054` supports prepared Claude sessions and native multiple-select questions, including select-all, clear and selected count. TypeScript checks and the native conversation interaction test passed; uncertain requests retain the same exact body and request ID.
- Public installer `1170d5d` includes the official Claude SDK only in the independent Claude container and packages committed worker source `d33b2b100c77`. Installer regression: **28 passed**. The container-only initialization probe makes zero model queries; authenticated Claude model/tool/approval/interrupt/restart tests remain outstanding because no Claude credentials are configured.
- Core `a03fb30c` resolves numeric assertions from frozen native evidence and performs supported arithmetic server-side. Unreferenced numeric literals and invalid/forged pointers are rejected. This does not certify every semantic claim in generated prose.

No repository push, production deployment or trading execution was performed.

## Real-model independent generation main flow (2026-11-12)

Scope: the remaining Copilot-owned generation main flow only. Authenticated Claude
testing is deferred at the user's request; no additional branch-flow matrix was run.

- Worker `6742fbf` fixes a real main-flow blocker: image preprocessing recursively
  decoded the text-only workflow contract and rejected its nested JSON Schema with
  `AGENT_INPUT_TOO_DEEP`. Text-only JSON prompts now remain verbatim; embedded image
  handling remains covered. Targeted adapter tests: **2 passed**.
- Core `466b03ae` includes the shared SDK's authoritative Strategy v3 risk/exit
  schemas and exit materialization contract in Copilot's own generation prompt.
  The real model had correctly reported these contracts missing from the generic
  `runtimeSpecs` object fields. Generation/compiler tests: **7 passed**.
- `tools/copilot_real_generation_smoke.py` exercises actual HTTP Copilot submission,
  durable worker, Core `/internal/ai/inference`, encrypted same-database Provider,
  private Unix bridge and authenticated native Codex CLI in a separate container.
  The native test configuration requests `gpt-6.1-sol`; Core receipts identify the
  configured provider as `codex`, revision **1**, with the same configuration digest
  across every model call. No mocked model output or prebuilt workflow is supplied.
- Two real-model runs passed after the fixes, taking **2** and **3** calls respectively
  within the existing two-repair bound. The final run additionally asserted actual
  QQQ/5m subscriptions, long-only close-above-open entry and ATR period **14**, multiple
  **1.5**. The candidate passed SDK validation and local native compilation, was
  `valid_candidate`, `adoptionEligible=true`, and was persisted in the same disposable
  MariaDB database as the Provider configuration. Completion was observed through SSE.
- Final session: `e8191c6a46954118b0db76114e875d06`; candidate/turn:
  `d5ddf02ac3a54c30a38e13e36878e170`; artifact hash:
  `1edb5a00a18f87b01bd30c85a5e58237f01ccea624bf42e0b30895c528d58df3`.
  Tested committed sources: core `466b03ae`, SDK `6dcb711`, worker `6742fbf`.
- Studio, SPEC and external MCP services were not connected. The Copilot generation
  service had no native-adoption client. Authorization used an ephemeral signed test
  grant verified by the real SDK; this is not evidence of a production Cloud binding.
  Only the existing native auth file was mounted read-only into the temporary Agent;
  no host model/MCP configuration, host HOME or Docker socket was mounted there.
  Temporary containers, bridge volume, native home and test database were removed.

Reproduction from the core repository (Docker and existing native Codex login required):

```sh
ATI_AI_TEST_DB_CONTAINER=ati-options-integration-db \
PYTHONPATH=.:src:../ati-shared-sdk/src:packages/broker-sdk/src \
python tools/copilot_real_generation_smoke.py
```

This validates committed source through actual model/API/database execution, not a
published installation package or production deployment. No import, deployment,
broker operation or order was performed; `executionAuthority` and `executionReady`
remained false. Existing unrelated working-tree changes were excluded via `git archive`.


## BUG-858: explicit plan execution and retained protection references

The plan execution dialog sends `executionMode: direct`: at confirmation, native Market Data determines market versus limit (BUY at/above entry and SELL at/below entry use market; otherwise the saved entry is the limit). Native Risk, Orders, and Broker Runner remain authoritative. The adapter adds no extra current-price interception; native Risk and broker refusals remain authoritative. The selected order payload is durably frozen before dispatch, and receipt recovery finds its original command before rerunning admission. Legacy conditional requests retain their original hashes and behavior; reopening them cannot switch execution mode or restart them. Request validity does not cancel an already submitted limit order.

Direct plans retain a native SPEC deployment for position protection. Its background workflow cannot emit entries. Orders persist the original signal references; only the scope-verified internal opening-order read exposes them to Risk. The shared EE binder initializes the exact lifecycle's initial stop and target, retaining them through state persistence and tighter stop updates. Missing or invalid protection remains a fail-safe exit and is labelled `protection_failure`, without claiming a price threshold was crossed.

The dialog shows native order IDs, statuses, quantities and fills and refreshes only on opening, explicit actions, order/runtime pushes or reconnect. The exact matching Markdown plan table is replaced by the executable table; other tables and stored answers are retained. During generation, the composer send control becomes Stop; the chart suggestion focuses the composer.

Incident evidence (2026-11-17, original UTC clocks): deployment 47 was accepted at 03:54:31; MNQ SELL order 1565 filled at 04:00:15 at 27385.50. Its linked BUY close 1566 filled at 04:00:23 at 27386.25. The actual close reason was `required_reference_stop_missing`, not a crossing of the saved 27445.00 stop or 27374.75 target. The saved close notes incorrectly used the 27384.25 observation as a stop threshold. Historical execution evidence is preserved; the display derives the corrected failure classification from its original reason.

The isolation build check also exposed pre-existing Strategy SPEC packaging gaps. Grounded fact resolution, plan compilation and product authority now live in `ati_shared_sdk.common.copilot`; service modules retain compatibility imports, and Strategy SPEC imports the SDK directly. No other service implementation directory is copied into its image. The image also includes its existing shared `src/performance_cache.py` utility. The isolated application-import and actual build/startup env-generator tests pass.


### User-confirmed SL/TP and optional split exits

The confirmation form uses editable native price comboboxes for SL/TP1, seeded from Copilot's grounded values. `Split take profit` is unchecked by default and only available above one unit. Opting in reveals TP2 (the second suggested target, or an explicitly missing value requiring input) and a TP1 quantity, defaulting to one unit. Without opting in, one TP closes the whole remaining position. Prices are quote currency per unit, not a total cash budget.

`stopLossPrice`, `takeProfitPrices` and `firstTakeProfitQuantity` are explicit confirmation inputs. Native validation requires a protective SL, ordered profitable targets, and valid tranche quantities (including whole futures contracts). Frozen Copilot answers/evidence are unchanged; the confirmed values are recorded separately as user overrides and retained with the exact retry request.

The shared `partial_take_profit.reference_price` semantic binds TP1 from the immutable opening signal and closes at most the confirmed quantity once. The remaining position retains its SL and final TP2. Live Risk/Orders scope and full/chunked historical replay use the same evaluator and reference binder. Regression covers a three-unit position closing one at TP1, then the remaining two at TP2 or SL, without repeating TP1 after state recovery.

Validation of this extension: 200 focused core tests passed; 258 SDK tests passed. One broader historical AST baseline guard for `_close_position` remains a pre-existing failure concerning older source-execution/observation branches; its method AST is identical to the previously deployed SDK HEAD. The new `_apply_signal` binding is explicitly reviewed in the parity guard and passes; no blanket parity exclusions or execution fallbacks were introduced. Frontend production build, combobox/checkbox/retry DOM checks, and isolated Chrome desktop/mobile/receipt checks passed.
