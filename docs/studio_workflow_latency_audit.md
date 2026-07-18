# Cloud Studio `/workflow context` Loading Latency Audit

Date: 2026-06-02

Scope: cloud Studio frontend `http://127.0.0.1:5174/workflow context`, focusing on backend/API requests triggered while loading the workflow context page.

## Summary

The long response times are not caused by a single backend endpoint being consistently slow. The main causes are:

1. The Studio frontend runs in Vite dev mode behind `frontend-studio` on port `5174`, and all API requests first pass through the Vite proxy.
2. `React.StrictMode` is enabled in `cloud/frontend-studio/src/main.tsx`, so mount-time `useEffect` hooks run twice in development. The first wave of base requests is duplicated.
3. The page triggers several independent data-loading `useEffect` chains on initial state settlement. After `refreshBase()` sets `workflow context`, `selectedWorkflowId`, `selectedPresetId`, `workflowDraft`, and `workflowRun`, more requests are immediately fired for workflow detail, spec summaries, runs, node runs, artifacts, templates, risk summary, and simulation templates.
4. Some endpoints return large payloads on initial page load:
   - `GET /strategy-studio/workflows/{workflow_id}`: about 353 KB.
   - `GET /strategy-studio/runs?workflow_id=...`: about 337 KB.
   - `GET /strategy-studio/runs/{run_id}/nodes`: about 173 KB.
   - `GET /agents/chat/sessions`: about 192 KB.
5. Several list endpoints return full nested records instead of lightweight summaries. This magnifies the cost when requests are duplicated or launched in parallel.

In the browser run on 2026-06-02, a fresh `/workflow context` load produced 35 fetch requests within 25 seconds. The user's screenshot shows 85 total requests; that can happen when DevTools preserves previous reloads, when StrictMode duplicate effects combine with repeated reloads, or when additional views/state updates are active.

## Runtime Path

The frontend does not call backend services directly from the browser.

`cloud/frontend-studio/vite.config.ts` configures:

| Browser path | Proxy target |
| --- | --- |
| `/strategy-studio/*` | Cloud Gateway `/studio/strategy-studio/*` |
| `/notifications/*` | Cloud Gateway `/studio/notifications/*` |
| `/studio/*` | Cloud Gateway |
| `/cloud/*` | Cloud Gateway |
| `/agents/*` | Cloud Gateway |

Therefore the screenshot timings are browser-to-`5174` timings, including browser scheduling, Vite proxy overhead, Cloud Gateway routing, upstream service time, and response body transfer/JSON parse pressure. The dev proxy must not fallback to direct Strategy Studio / Agents / Platform service ports; direct service URLs are reserved for health checks, service-internal routing, or manual diagnostics.

## Browser Measurements

Fresh load: `http://127.0.0.1:5174/workflow context`, waited 25 seconds after `domcontentloaded`.

### Grouped Request Timings

| Request | Count | Max duration | Encoded bytes total | Notes |
| --- | ---: | ---: | ---: | --- |
| `/agents/chat/sessions` | 2 | 2834 ms | 384396 | Duplicated by StrictMode; large full session payload. |
| `/strategy-studio/workflow context` | 2 | 2550 ms | 68598 | Duplicated base load. |
| `/strategy-studio/runtime/profiles` | 2 | 2112 ms | 2022 | Duplicated base load; small body but still delayed by initial request wave. |
| `/studio/releases/packages` | 2 | 2103 ms | 24 | Duplicated base load; body is only 12 bytes, so delay is scheduling/proxy/backend queue, not payload. |
| `/strategy-studio/workflows` | 2 | 2094 ms | 4782 | Duplicated base load. |
| `/strategy-studio/presets` | 2 | 2088 ms | 7306 | Duplicated base load. |
| `/strategy-studio/node-registry` | 2 | 2082 ms | 34506 | Duplicated base load. |
| `/strategy-studio/workflows/wf-852022f9be` | 1 | 1078 ms | 353432 | Large detail response includes workflow plus run data. |
| `/strategy-studio/spec/summary?...wf-852022f9be` | 3 | 1040 ms | 16953 | Fetched once in `refreshBase`, then again in workflow detail effect; observed 3 copies in browser run. |
| `/strategy-studio/runtime/summary?...wf-852022f9be` | 3 | 1032 ms | 7731 | Same duplication pattern as spec summary. |
| `/strategy-studio/spec/deployments?...wf-852022f9be` | 3 | 975 ms | 36 | Body is tiny; duplicated and delayed by request wave. |
| `/strategy-studio/runs?workflow_id=wf-852022f9be` | 1 | 881 ms | 336666 | Large full run list response. |
| `/strategy-studio/presets/stock_swing_trend_breakout_research` | 1 | 849 ms | 12250 | Auto-loads first selected preset detail even while active view is workflow context. |
| `/sim/templates` | 1 | 772 ms | 742 | Triggered after workflow draft loads, even if simulation UI is not active. |
| `/risk/spec-summary?symbol=MNQ` | 1 | 737 ms | 11344 | Triggered after workflow draft loads. |
| `/strategy-studio/runs/{run_id}/nodes` | 2 | 389 ms | 346870 | Duplicated due dependency on `workflowDraft?.nodes` and `workflowRun` state changes. |
| `/strategy-studio/spec-templates/risk` | 1 | 374 ms | 873 | Support data loaded eagerly. |
| `/strategy-studio/spec-templates/ee` | 1 | 355 ms | 1515 | Support data loaded eagerly. |
| Artifact preview/page/chart | 3 | 281 ms | 38393 | Triggered automatically for selected run node. |

### Controlled Fetch Measurements

After the page was loaded, the same endpoints were fetched manually from the browser page context.

Sequential single fetch samples:

| Request | Duration | Bytes |
| --- | ---: | ---: |
| `/strategy-studio/workflow context` | 626 ms | 34074 |
| `/strategy-studio/workflows` | 889 ms | 2261 |
| `/strategy-studio/node-registry` | 457 ms | 16697 |
| `/strategy-studio/presets` | 181 ms | 3603 |
| `/studio/releases/packages` | 154 ms | 12 |
| `/strategy-studio/runtime/profiles` | 167 ms | 1011 |
| `/agents/chat/sessions` | 993 ms | 186183 |
| `/strategy-studio/workflows/wf-852022f9be` | 553 ms | 353431 |
| `/strategy-studio/spec/summary?...wf-852022f9be` | 1159 ms | 5651 |
| `/strategy-studio/spec/deployments?...wf-852022f9be` | 93 ms | 12 |
| `/strategy-studio/runtime/summary?...wf-852022f9be` | 306 ms | 2577 |
| `/strategy-studio/runs?workflow_id=wf-852022f9be` | 164 ms | 336666 |
| `/strategy-studio/runs/{run_id}/nodes` | 83 ms | 173435 |
| `/risk/spec-summary?symbol=MNQ` | 147 ms | 11336 |
| `/sim/templates` | 107 ms | 742 |

Parallel fetch of the same 15 URLs completed in 811 ms wall time. This confirms that most endpoints are not intrinsically 2-12 seconds slow when isolated; the initial page load suffers from duplicated effects, chained eager loads, large response bodies, and dev-proxy/browser scheduling.

## Source-Level Trigger List

### 1. StrictMode duplicates mount effects

File: `cloud/frontend-studio/src/main.tsx`

`React.StrictMode` wraps the app. In dev mode React intentionally mounts, unmounts, and remounts components to expose unsafe effects. Current data-loading effects are not idempotent or request-coalesced, so mount-time requests run twice.

Affected initial effects:

| Effect | File lines | Requests |
| --- | --- | --- |
| `refreshBase()` initial load | `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1427-1497` | workflow context, workflows, presets, releases packages, node registry, runtime profiles, spec summary, deployments, runtime summary |
| `loadAgentSessions()` | `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1499-1523` | agents sessions |

### 2. `refreshBase()` duplicates data later fetched by workflow detail effect

File: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1427-1584`

`refreshBase()` loads:

- `fetchSpecSummary`
- `fetchSpecDeployments`
- `fetchRuntimeSummary`

Then it sets `workflow context` and `selectedWorkflowId`. The workflow detail effect depends on `[selectedWorkflowId, workflow context?.contextId]` and loads the same three endpoints again together with `fetchWorkflowDetail`.

Observed result: `spec/summary`, `spec/deployments`, and `runtime/summary` were requested 3 times during one browser load.

### 3. Agent sessions list returns full sessions and is duplicated

Files:

- `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1499-1523`
- `cloud/frontend-studio/src/services/agentsApi.ts:57-99`
- `cloud/backend/src/agents_service/api.py:239-241`
- `cloud/backend/src/agents_service/repository.py:126-156`

The list endpoint returns `AgentChatSessionListResponse` with full `AgentChatSession` objects, including messages, artifacts, context, and LLM logs. The observed payload was about 192 KB per request and it was requested twice on fresh load.

Optimization should split session list summary from session detail.

### 4. Workflow detail includes full run data

Files:

- `cloud/frontend-studio/src/services/studioApi.ts:921-924`
- `cloud/backend/src/strategy_studio_service/service.py:941-955`

`get_workflow()` returns `workflowRuns=workflow_runs`. For the selected workflow, the workflow detail response was about 353 KB. The page separately calls `/strategy-studio/runs?workflow_id=...`, so the run data is transferred again.

Optimization should remove full run data from workflow detail or make it opt-in.

### 5. Run list and run node APIs return heavy nested payloads

Files:

- `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1968-2062`
- `cloud/frontend-studio/src/services/studioApi.ts:1247-1255`
- `cloud/backend/src/strategy_studio_service/service.py:3755-3775`
- `cloud/backend/src/strategy_studio_service/repository.py:738-798`

`list_workflow_runs()` returns full run states. `list_workflow_run_nodes()` returns all node runs with input/output previews. In the measured run:

- `/strategy-studio/runs?workflow_id=...`: about 337 KB.
- `/strategy-studio/runs/{run_id}/nodes`: about 173 KB and requested twice.

Optimization should introduce summary/list endpoints and lazy-load node details only when the user opens the run detail panel.

### 6. Hidden views eagerly load data

Files:

- Release package detail/version/bundle/compare chain: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1665-1791`
- Preset detail: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1793-1821`
- Support specs/templates: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:1626-1663`
- Run nodes and artifact preview/chart/page: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx:2033-2085`

The active view is `workflow context`, but the page still initializes state for Presets, Releases, Runtime, Agents, and run artifact panels. Some requests are avoided if no selected package exists, but preset detail, support specs, run list, run nodes, and artifacts still load eagerly.

Optimization should gate these effects by `activeView` or by explicit panel visibility.

### 7. No request coalescing/cache layer in Studio API client

Files:

- `cloud/frontend-studio/src/services/studioApi.ts:857-879`
- `cloud/frontend-studio/src/services/agentsApi.ts:62-76`

`requestJson` directly calls `fetch` each time. There is no in-flight dedupe, no TTL cache for static metadata (`node-registry`, runtime profiles, templates), and no cancellation via `AbortController`. Cancel flags prevent state updates but do not cancel network work.

## Optimization Checklist

### P0: Remove duplicate initial requests

Recommended changes:

1. Add in-flight request coalescing in `cloud/frontend-studio/src/services/studioApi.ts` and `cloud/frontend-studio/src/services/agentsApi.ts` for idempotent GET requests.
2. In `refreshBase()`, do not fetch spec summary/deployments/runtime summary if `loadWorkflow` will fetch them immediately after `selectedWorkflowId` is set.
3. Or keep them in `refreshBase()` and pass the already-fetched payload into state in a way that suppresses the duplicate workflow effect fetch.
4. Add `AbortController` to effect cleanup so the first StrictMode pass cancels in-flight requests instead of only suppressing state updates.

Expected impact:

- Base load duplicate requests drop from 2 to 1 per endpoint in dev.
- `spec/summary`, `spec/deployments`, `runtime/summary` drop from 3 to 1 per selected workflow.

### P0: Stop loading inactive panels on workflow context first paint

Recommended changes:

1. Gate `fetchAgentSessions()` by `activeView === 'agents'` or load only lightweight session summaries on first paint.
2. Gate preset detail by `activeView === 'workflow-market'`.
3. Gate release detail/version/bundle/compare by `activeView === 'releases'`.
4. Gate run list, run nodes, and artifact preview/chart/page by `activeView === 'runtime'` or an explicitly open run detail panel.
5. Gate `risk/spec-summary`, `sim/templates`, and spec templates by the editor section that actually needs them.

Expected impact:

- Workflows first paint should load only workflow context/workflows/basic selected workflow metadata.
- Large requests for sessions, runs, run nodes, artifact chart, and preset detail move off the critical path.

### P1: Split heavy list/detail endpoints

Backend API changes to confirm before implementation:

1. `GET /agents/chat/sessions`
   - Current: full sessions with messages/artifacts/context/logs.
   - Proposed: summary list only: `sessionId`, `agentId`, `title`, `state`, `messageCount`, `artifactCount`, `updatedAt`, maybe `lastMessagePreview`.
   - Add or keep `GET /agents/chat/sessions/{session_id}` for full detail.
2. `GET /strategy-studio/workflows/{workflow_id}`
   - Current: workflow detail plus `workflowRuns`.
   - Proposed: workflow detail without full run map by default.
   - Optional query: `?include_runs=1` if any legacy UI still needs it.
3. `GET /strategy-studio/runs?workflow_id=...`
   - Current: full run states, including nested node runs/output summaries.
   - Proposed: run summaries only: ids, status, timestamps, outputNodeId, aggregate summary, node counts.
   - Add detail endpoint for one run.
4. `GET /strategy-studio/runs/{run_id}/nodes`
   - Current: full node input/output previews for every node.
   - Proposed: node summaries by default; load individual node details through `/runs/{run_id}/nodes/{node_id}` only when selected.

Expected impact:

- Reduce first-load bytes by hundreds of KB.
- Avoid JSON serialization/parse cost for data not visible in the current view.

### P1: Cache static metadata

Candidate GETs:

- `/strategy-studio/node-registry`
- `/strategy-studio/runtime/profiles`
- `/strategy-studio/spec-templates/risk`
- `/strategy-studio/spec-templates/ee`
- `/sim/templates`

Recommended approach:

- Client-side TTL/in-flight cache for static metadata.
- Backend `ETag` or `Cache-Control` where content is static for the running process.

### P2: Add latency instrumentation

Recommended changes:

1. Add server-side access logs with duration for Strategy Studio and Agents APIs.
2. Add frontend request timing logs behind a debug flag for Studio API calls.
3. Track browser first-load request count, total encoded bytes, and P95 request duration in a small dev diagnostic panel or console table.

This will make future regressions visible without manually using DevTools.

## Proposed Confirmation Items

Before changing code, confirm these behavior changes:

1. It is acceptable for `/workflow context` first paint to omit Agents, Releases, run details, and artifact previews until the corresponding view/panel is opened.
2. It is acceptable to change `GET /agents/chat/sessions` to return summaries, with full session detail loaded lazily.
3. It is acceptable to change `GET /strategy-studio/workflows/{workflow_id}` to stop embedding `workflowRuns` by default.
4. It is acceptable to change `GET /strategy-studio/runs` to return run summaries by default and add a full-detail path if needed.
5. It is acceptable to add GET request coalescing and short-lived client cache for static metadata.

## Target Outcome

After the P0/P1 changes, expected `/workflow context` first-load target:

- Request count: under 15 for initial workflow context view.
- Duplicate GETs: 0 for identical URL during one load.
- Initial encoded API bytes: under 200 KB, excluding user-opened detail panels.
- Most first-load requests: under 500 ms locally through Vite proxy.
- Heavy data such as workflow run nodes, artifacts, full agent sessions, and release bundles should load only on demand.

## Fix Progress

Updated: 2026-06-02

### Completed Fixes

1. Added in-flight GET request coalescing.
   - Files:
     - `cloud/frontend-studio/src/services/studioApi.ts`
     - `cloud/frontend-studio/src/services/agentsApi.ts`
   - Effect: duplicate StrictMode GETs for identical URLs share one network request.

2. Added short TTL caching for static Studio metadata.
   - Cached endpoints:
     - `/strategy-studio/node-registry`
     - `/strategy-studio/runtime/profiles`
     - `/strategy-studio/spec-templates/risk`
     - `/strategy-studio/spec-templates/ee`
     - `/sim/templates`

3. Removed duplicate spec/runtime prefetch from `refreshBase()`.
   - File: `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx`
   - Effect: `spec/summary`, `spec/deployments`, and `runtime/summary` are loaded by the selected workflow detail path only.

4. Deferred non-workflow context data loads by active view.
   - Agents sessions load only in `agents`.
   - Preset detail loads only in `workflow-market`.
   - Release package detail/version/bundle/compare loads only in `releases`.
   - Workflow runs, run nodes, and artifact previews load only in `runtime`.
   - Support spec/template data loads only in `spec-market`.

5. Reduced heavy backend payloads while keeping detail endpoints intact.
   - `GET /strategy-studio/workflows/{workflow_id}` no longer includes `workflowRuns` by default.
   - `GET /strategy-studio/workflows/{workflow_id}?include_runs=true` remains available for callers that explicitly need embedded runs.
   - `GET /strategy-studio/runs?workflow_id=...` returns run summaries with `output=null` and `nodeRuns=[]`.
   - `GET /strategy-studio/runs/{run_id}/nodes` returns node summaries with `inputs={}` and `output=null`.
   - `GET /strategy-studio/runs/{run_id}` and `/runs/{run_id}/nodes/{node_id}` still return full details.
   - `GET /agents/chat/sessions` returns session summaries; `GET /agents/chat/sessions/{session_id}` returns full session detail.

6. Updated Agents frontend detail loading.
   - Session list uses lightweight summaries.
   - Selected session detail is fetched lazily and cached in the page state.

### Verification

Commands run:

| Command | Result |
| --- | --- |
| `npm run build` in `frontend-studio` | Passed |
| `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m pytest tests/test_server_agents_proxy_auth.py tests/common/test_strategy_studio_phase2.py -q` | Passed: 7 tests |
| `./cloud/scripts/run/frontend_studio.sh check` | Still blocked by existing ESLint 9 flat-config issue: `eslint.config.js` missing |

Services restarted:

```bash
docker compose -f docker/docker-compose.yml restart frontend-studio strategy-studio-service agents-service
```

### Post-Fix Browser Measurement

Fresh load: `http://127.0.0.1:5174/workflow context`, waited 15 seconds after `domcontentloaded`.

| Metric | Before | After |
| --- | ---: | ---: |
| Fetch request count | 35 | 10 |
| Duplicate GET groups | Multiple | 0 |
| Max request duration | 2834 ms | 59 ms |
| `GET /strategy-studio/workflows/{workflow_id}` payload | about 353 KB | about 16.7 KB |
| Agents sessions on workflow context first paint | 2 requests, about 384 KB total | 0 requests |
| Runs list on workflow context first paint | 1 request, about 337 KB | 0 requests |
| Run nodes on workflow context first paint | 2 requests, about 347 KB total | 0 requests |
| Artifact preview/page/chart on workflow context first paint | 3 requests | 0 requests |

Post-fix first-load request groups:

| Request | Count | Max duration | Encoded bytes |
| --- | ---: | ---: | ---: |
| `/strategy-studio/workflows/wf-852022f9be` | 1 | 59 ms | 16692 |
| `/strategy-studio/spec/summary?...wf-852022f9be` | 1 | 56 ms | 5651 |
| `/strategy-studio/spec/deployments?...wf-852022f9be` | 1 | 54 ms | 12 |
| `/strategy-studio/runtime/summary?...wf-852022f9be` | 1 | 53 ms | 2577 |
| `/strategy-studio/workflow context` | 1 | 49 ms | 34299 |
| `/strategy-studio/workflows` | 1 | 48 ms | 2391 |
| `/studio/releases/packages` | 1 | 47 ms | 12 |
| `/strategy-studio/node-registry` | 1 | 47 ms | 17253 |
| `/strategy-studio/presets` | 1 | 45 ms | 3653 |
| `/strategy-studio/runtime/profiles` | 1 | 45 ms | 1011 |
