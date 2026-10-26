# Trading browser authentication

## Scope and migration

Trading browser sessions now use short access JWTs and durable HttpOnly refresh cookies. The frontend opts into the new flow; passwords and access tokens must not be persisted in browser storage. Existing sessions without the new cookie need one explicit login. No Cloud/MCP authorization or real deployment settings are changed.

Source baseline: algo-trader e235a7a4b72a33aaff3d0c1748c838f236a62a27. This is a Trading-only implementation; no SDK source patch is required.

## Browser API contract

- POST `/api/login` (also `/login`), JSON `{username,password}`, `X-ATI-Client: browser`, browser Origin and credentials included. Returns `{access_token,token_type:"bearer",expires_in}`. Browser access defaults to 900 seconds; keep it only in memory
- POST `/api/auth/refresh`, empty body, credentials included, `X-ATI-CSRF: 1`, exact trusted Origin. Same access response; no access token is required to refresh
- POST `/api/auth/logout`, credentials included, `X-ATI-CSRF: 1`, exact trusted Origin. Returns 204 and expires the refresh cookie after revocation commits. A present browser bearer also revokes that family. Repeat logout is safe
- The backend also registers `/auth/refresh` and `/auth/logout` for proxies such as the bundled Nginx that strip the `/api` prefix. Browsers must continue using `/api/auth/*`; the refresh cookie remains scoped to `/api/auth`. Both backend route shapes enforce identical Origin/CSRF and HTTPS rules
- Existing `/api/auth/me` and other API calls use `Authorization: Bearer <access>`
- Refresh is the host-only `ati_trading_refresh` cookie, Path `/api/auth`, HttpOnly, Secure by default, SameSite=Lax. Cookie Max-Age is the remaining minimum of the idle and absolute lifetime. No raw refresh is returned in JSON or written to the server store
- All authentication responses are no-store. Refresh failures do not set or delete cookies; this prevents a late failed request from overwriting a newer login

Status handling:

- 401 with `detail.code=refresh_invalid`: refresh missing, invalid, expired, revoked or a proven old-token replay outside grace; require explicit login
- 403 with `detail.code=csrf_rejected` or `secure_transport_required`: configuration/origin/transport problem, not a password or expiration error
- 503 with `detail.code=auth_unavailable`: retryable store/authorization availability failure; retain recovery state
- Wrong login credentials retain the existing 403 response. Business 403 is never a generic signal to refresh or erase identity

The final implementation has no 409 refresh-conflict branch. A lost first rotation response can be recovered within the 10-second grace. Beyond the bounded window a proven consumed token revokes the family, deliberately requiring reauthentication.

## Rotation, persistence and revocation

The cookie is opaque to clients. Internally it contains version, random family ID, generation, random/pseudorandom nonce and a domain-separated HMAC proof. The store retains only current/previous token hashes, a keyed credential-version fingerprint and family metadata. It does not retain raw refreshes or an unbounded list of consumed tokens.

Refresh/logout/create use SQLite BEGIN IMMEDIATE transactions. A valid current token rotates once; the immediate predecessor can derive exactly the same child for 10 seconds. The child does not rotate again during that window. Grace retries return the identical access JWT with fixed issue/expiry times and do not extend idle or absolute deadlines. Any older valid proof outside that window revokes the family. Invalid/forged proofs cannot revoke another family.

Default bounds are 15-minute access, 7-day idle and 30-day absolute lifetime. Both the configuration loader and store cap these maxima. Sliding renewal never extends the absolute deadline. Expired families are purged during login/refresh. Every HTTP browser token is checked against the durable family; logout, changed configured username/password and replay invalidate access as well as refresh. Legacy bearer tokens remain stateless until their original expiration, by explicit compatibility design.

SQLite defaults to `$DATA_DIR/trading-browser-sessions.sqlite3`, or `data/trading-browser-sessions.sqlite3`. It is created with mode 0600 and survives process restarts. Existing source compose mounts the project at `/app`; existing GHCR compose mounts `../data:/app/data`, and the image sets DATA_DIR=/app/data. No new volume is introduced. All backend workers must use this same local file. This implementation is for the existing single-host backend topology; multi-host replicas require a shared transactional database adapter, not a network filesystem containing this SQLite file. Deployment must verify the actual persistent mount and worker topology; source compose is not evidence of the running configuration.

Active validation is a read transaction, not an immediate write transaction. DB failures/lock timeouts fail closed with 503 rather than pretending the session expired. Auth DB work runs off the event loop.

## WebSocket contract

Preferred browser endpoint: `/ws/events`, no token in the URL. The server accepts transport, validates Origin, then waits at most 10 seconds for `{type:"auth",token:<in-memory access>}`. No welcome, snapshots, subscription or command handling occurs before authentication and EULA checks. The normal protocol follows the welcome.

The legacy token query parameter remains available only for the pre-existing nonbrowser JWT format. Browser JWTs in query strings are rejected; new clients must not put secrets in URL/access logs.

Browser access expiry is checked in memory on every send/command. Inbound commands get fresh family/EULA validation. Outgoing events reuse at most a five-second family validation lease, avoiding a new SQLite connection for every market tick. Idle connections recheck at most every five seconds. Local logout forces validation and closes matching active sockets immediately. Expired/revoked access closes 4401; temporary store failure closes 1013. Normal disconnects remain unrelated to login state.

## EULA permissions

The credential form links directly to `https://ati.broyustudio.com/terms`. Opening or retrying sign-in does not fetch the local EULA API or collect versioned consent. After authentication, the existing EULA gate checks the account's acceptance and requests explicit consent when required.

A recovered identity does not imply permission to use Trading. For new browser access, `/auth/*` and `/license/*` remain reachable; other business HTTP requests return 403 `detail.code=eula_acceptance_required` until the existing license manager confirms the current EULA for that username. Browser WebSockets close 4403 `eula_acceptance_required` before business traffic. Existing sockets also recheck acceptance on fresh validation; source license-state caching still applies (SDK default one second), in addition to the outgoing lease.

GET `/api/license/eula/current` retains version/document_path/content and adds `accepted:boolean` and `accepted_version:string|null`. Supplying an expired/invalid bearer gets 401; public pre-login document reads return accepted=false. POST `/api/license/eula/accept` supports `{agreed:true,version:<displayed version>}` and returns the same acceptance fields. If the submitted version no longer matches the current version, it returns 409 with `detail.code=eula_version_changed` and `detail.current_version`, without calling the acceptance method. The client must fetch and display the updated agreement and obtain another explicit acceptance. Older clients that omit `version` retain the existing `{agreed:true}` behavior. Refresh never calls accept and never changes consent records. Failed acceptance/reload remains gated; a new EULA version gates the session again. Legacy bearer permission behavior is unchanged.

The version guard rejects ordinary stale-document submissions before persistence. The existing SDK acceptance method reloads license state independently, so this route-level check is not an atomic compare-and-save against an external version update between those reads. Strict atomic version binding requires an SDK persistence contract change; this backend-only patch does not make that stronger guarantee.

## Audience and legacy compatibility

Browser JWTs have an isolated domain-derived key, `iss=ati-trading`, `aud=ati-trading-browser`, token_use=access and a family ID. Browser-looking or wrong-audience tokens cannot fall back to legacy verification. The unchanged SDK's current legacy JWT generator emits only sub/roles/iat/exp; that format and nonbrowser login remain supported. New browser credentials cannot be reused as Cloud/MCP or direct downstream service credentials.

The existing Strategy Spec gateway is the only inspected route forwarding user Authorization. After gateway family verification it exchanges browser authorization into an existing service JWT with the same principal/roles and at most 60 seconds, additionally capped by the remaining browser access expiry. It never forwards the browser refresh or browser-key JWT. Legacy Authorization passthrough remains unchanged. The short service token is server-to-server only and has the existing downstream stateless revocation window; already-authorized in-flight operations may complete after logout.

Nonbrowser login now correctly uses TOKEN_EXPIRE_MINUTES instead of the nonexistent jwt_expiry_minutes field. Existing configured lifetimes are preserved; a 120-minute fixture returns and signs exactly 7200 seconds.

## Configuration and deployment checks

New optional settings: BROWSER_ACCESS_MINUTES (1–15), BROWSER_REFRESH_IDLE_DAYS (1–7), BROWSER_REFRESH_ABSOLUTE_DAYS (1–30), BROWSER_SESSION_DB_PATH, BROWSER_AUTH_ALLOWED_ORIGINS (exact comma-separated origins), BROWSER_COOKIE_SECURE (default true).

The bundled `.env.example` explicitly allows `http://localhost:5173` and `http://127.0.0.1:5173` for the local frontend proxy. Existing `.env` files need these origins added to `BROWSER_AUTH_ALLOWED_ORIGINS` as well, followed by an API restart. `APP_CORS_ALLOW_ORIGINS=*` does not configure browser authentication. Add the exact public HTTPS origin to the auth allowlist for remote proxy deployments.

Auth trusts exact same origin from the server URL or the dedicated explicit auth allowlist. It never treats general CORS `*`, a sibling/suffix host or `Origin:null` as authorization, and does not read arbitrary forwarded headers. If TLS terminates at a proxy without a preserved trusted origin, configure the exact public HTTPS origin. Remote plaintext browser origins are rejected. Secure=false is permitted only for explicit loopback development with loopback request and Origin hosts. Verify real HTTPS/cookie/origin/mount settings before deployment; this work does not inspect or change production secrets/settings.

## Verification

58 focused and existing regression tests passed during implementation, including actual HTTP/WS routers, two-worker/thread rotation and logout races, lost-response retry, bounded hash-only storage, forged replay resistance, idle/absolute expiry, password change, cookie flags/Origin/CSRF, no-store failures, legacy lifetime, EULA accept failure/reload/version change, existing WS cleanup, service-proxy principal/expiry and bounded WS DB calls. Ruff and git diff --check passed. Full application import passed. This is not a full repository or live browser/restart/deployment test.

A local synthetic 8-thread run of 500 validates plus 50 refreshes completed in 0.209 seconds (median 2.296ms, p95 6.044ms, max 34.465ms). It demonstrates absence of per-tick write locking in this fixture, not production capacity.
