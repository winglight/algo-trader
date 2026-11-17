# BUG-869: request origins and authenticated live measurements

## Live acceptance recorded on 2026-11-17 (Asia/Shanghai)

Five user-triggered `GET /copilot/sessions` reads from the existing authenticated Chrome session returned HTTP 200 in **968.160, 963.236, 474.122, 681.975 and 438.498 ms**. Median: **681.975 ms**; maximum: **968.160 ms**. All five samples satisfy the requested one-second threshold. This is a five-sample observation at this client, not a global latency guarantee. It does not claim other endpoints, including `sessions/resolve`, are under one second.

The response `Server-Timing` reports authorization at 2.05–2.39 ms and query execution at 6.75–19.42 ms. These are measurements of the actual deployed endpoint, not the earlier disposable database benchmark. The sanitized record is [BUG-869-live-sessions-20261117.json](evidence/BUG-869-live-sessions-20261117.json).

The live Network capture contained nine requests: initial resolve, capabilities and messages; five manual recent-chat list reads; and **one** events stream. The stream displayed 8.8 minutes. No `/specs/deployments`, `/risk/exit/summary` or `/orders/spec-daily-metrics` read appeared during the observation. The still-open stream was omitted from the exported HAR's eight completed entries. The browser tab created for diagnosis was closed afterwards.

Only metadata is committed. Raw HAR, credentials, request headers and conversation response bodies remain outside Git. The observed assets were `index-CVuibDiG.js` and `dashboard-core-BHKAUYov.js`; presence of the added Server-Timing is established, but the running instance's complete Git revision was not independently established.

## Where the three-read pattern comes from

| Request | Actual caller | Automatic trigger |
| --- | --- | --- |
| `/specs/deployments` | `SpecStrategiesPanel.refresh` | Initial screen read, or an `onOpen` after that subscription has already opened |
| `/risk/exit/summary?limit=80` | `ExitEngineCompactPanel.refresh` | Initial screen read, or an `onOpen` after that subscription has already opened |
| `/orders/spec-daily-metrics` | `SpecStrategiesPanel` metrics effect | Visible deployment IDs change, or `refresh` increments `metricsRevision` |

Both panels also have explicit manual refresh actions. Copilot's recent-chat menu itself calls only `/copilot/sessions`; it does not call these three APIs. A shared WebSocket reopen therefore creates the exact deployment/summary/metrics request pattern: the first two reads are reconnect compensation, and the deployment read causes the third. A genuine reconnect still needs one compensation read because pushes can be missed during the outage, as required by AGENTS.md.

The new regression establishes a defect in open-notification delivery: `ManagedWebSocket.handleOpen` iterates a live subscriber Map. A subscriber added inside another subscriber's `onOpen` is visited in that iteration, while `subscribe` has also queued an open callback for it. Unmodified main delivers **two** callbacks on the same socket; the saved baseline test fails with `reentrant: 2` instead of 1. Consumers with an `opened` flag interpret the second callback as a reconnect and can issue unnecessary snapshot reads. A queued notification also used to run even if that particular socket had already closed.

The repair records which physical socket each subscriber has already been notified about, verifies queued callbacks still belong to the current open socket, and ignores repeated native open notifications. Genuine new sockets still notify every surviving subscriber once. The equivalent reentrant connected-callback case in shared SSE uses a per-observer transport epoch to prevent duplicate delivery.

This identifies and reproduces a concrete source of the three-read signature. The historical screenshot contains no request stack or associated WebSocket trace, so it cannot prove the exact historical disconnect/notification sequence. The current live menu/layout observation does not reproduce the old extra reads; that limitation must remain explicit.

## Verification and release boundary

- 31 Copilot, WebSocket, realtime and auth test files pass, including the new reentrant-registration baseline regression.
- The actual-component regression confirms zero extra reads for menu/layout/token renewal and duplicate open notification; a real simulated transport reconnect causes exactly one deployment, summary and metrics read, while the independent Copilot SSE stays open.
- SSE tests confirm a peer registered during a connected callback gets one notification and shares the transport. Existing cursor, replay, auth and cleanup cases pass.
- Production build/typecheck, changed-file ESLint and whitespace checks pass. The previously documented unrelated full-suite DashboardPage layout regex failure is not reported as fixed.

The new callback-delivery repair is source-only until a separate authorized release. These live timings verify the currently running sessions endpoint; they do not assert that this new commit is already deployed. No deployment, restart, AI turn submission, strategy mutation, order or account action was performed. Submit to retest, not the end node.
