# Options logs in the existing Local Logs modal

The Options runtime writes structured rotating logs to
`/app/logs/options_service/options_service.log` using the shared SDK logger.
The local Options profile mounts only `logs/options_service`; the independent
VPS project mounts the same subdirectory of `OPTIONS_PUBLIC_RUNTIME_DIR`.
This must be the public installation used by the existing backend, not the
source checkout. The deploy helper exports its already-selected public runtime
path. No service is started or recreated by reading logs.

The backend discovers this source dynamically. Administrators can open the
existing Logs modal and select **Options service / 期权服务**. The API token remains
`options_service`; list and SSE summaries expose the actual source `module`,
separate from the original Python logger. Lazy detail remains signed, bound to
the current administrator and redacted by the existing backend projection.

## Deployment components (performed separately by the operator)

- Update the backend for source-module summary metadata and any gateway
  diagnostics shipped in the current root revision.
- Build the normal frontend from the root's recorded `frontend` gitlink.
- Rebuild/recreate `options-service` using the updated Options Compose so the
  log mount takes effect. A simple restart does not apply volume changes.
- Do not restart unrelated trading containers or change broker/account/grants
  merely to inspect logs.

## MCP diagnosis

A backend rejection occurs before Options; select the backend/API source and
search `/options-api/v1/mcp` (or `local_mcp.request`) first. A request arriving
at Options is recorded as `options.mcp.request` with fixed path, allowlisted
HTTP method, HTTP status and server-generated request ID. Gateway and Options
IDs are independently generated, not client-provided identities.

These diagnostic events never serialize query strings, OAuth state/code,
request bodies, Authorization/Cookie headers or tokens. Do not paste raw
credentials or full authorization URLs into bug reports. Use only time, fixed
path/method/status/reason and request ID. Absence of an Options event is not
proof of failure at Options; inspect the upstream backend event instead.
