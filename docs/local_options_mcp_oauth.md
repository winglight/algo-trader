# Local Options MCP OAuth (REQ-171)

HTTP endpoint: `/options-api/v1/mcp`. This is a **Local** resource, not the Studio
resource or a relay accepting Studio tokens. Existing browser bearer and stdio
credentials remain supported; no stdio environment or broker tools are exposed.
Requires the sibling `ati-shared-sdk` source at commit
`068604340fcf949e204dce70dc4beeed491c4329` or a descendant retaining that API.
The deployment's existing named build context must include that SDK revision;
copying only this repository's files onto an older SDK is not a valid rollout.

## Configuration and normal connection

Set `OPTIONS_MCP_PUBLIC_ORIGIN` to the deployment's explicit canonical external
origin (for example `https://ati-trading.broyustudio.com`). No trailing slash,
path or query; HTTPS except isolated loopback development. Metadata never trusts
Host or forwarded headers. The proxy must preserve the canonical Host on the
authorization page. An absent/invalid origin disables OAuth with a retryable 503;
it does not create credentials or derive trust from incoming requests.

The existing DATA_DIR browser-session SQLite file stores the OAuth tables, mode
0600. Keep it on the same persistent local filesystem for all Gateway workers,
not a network filesystem. No production credentials or configuration were
created by this change. Code publication is not deployment.

Discovery:
- `/.well-known/oauth-protected-resource/options-api/v1/mcp` (root fallback also available)
- `/.well-known/oauth-authorization-server`
- Browser authorization, registration, token and revocation endpoints are under
  `/api/auth/mcp/oauth/`; existing nginx `/api` rewrite aliases use the same handlers.

Connect the HTTP endpoint in a client, sign in using the existing **ATI Trading**
account, then select and approve the exact capabilities you want. Signing in alone grants
nothing. At the user's explicit product-policy request, initial discovery requests
all five capabilities: `local-options:connect`, `local-options:read`,
`local-options:prepare`, `local-options:trade`, and `local-options:account-admin`.
The consent page displays all capabilities allowed by the current native user and
this client registration, not only the initial requested list. Only connect is
required; optional capabilities start unchecked. The page labels requested versus
additional capabilities and highlights order submission/change/cancellation and
account-policy activation before the user chooses Authorize selected or Cancel.
Requesting all is not granting all; selecting only connect/read remains read-only, and existing grants/refresh tokens never gain capabilities
from a changed discovery default. There is no added per-order human-confirmation workflow.
Existing native permissions, EULA, lease/entitlement, ownership, current account
and Risk protections remain mandatory. Real connection authorization is a user
action, not something performed by engineering tests.

Browser grant inventory: `GET /api/auth/mcp/grants`; revoke an owned family with
`POST /api/auth/mcp/grants/{id}/revoke`, exact Origin and `X-ATI-CSRF: 1`.
These use the current HttpOnly Trading cookie, not bearer credentials or a new
password database. OAuth consent deliberately does **not** accept the previous
browser refresh cookie, even inside the browser refresh retry grace window.

## Protocol and lifecycle

### Account-independent trading plans

`OptionPlanSpec` stores the combination's economic contracts, quantity, entry
price, SL/TP, algorithm and schedule. It has no account, broker connection
generation or provider contract bindings. Reading, editing, saving or stopping
future entries for a plan does not require Runner/account discovery.

`start` and daily execution resolve the system's currently bound execution
account and qualify the same economic contracts into a separate
`OptionExecutionSpec`. The concrete round retains that context alongside its
source plan ID, version and economic hash. Orders, fills, positions, Risk and
Guardian refer to that round's actual scope; reconnecting Runner does not alter
or invalidate the saved plan. A connection change during qualification is still
an execution read failure, with no synthetic order or successful state.

Legacy account-bound plan payloads and references are verified against their
original hashes before an explicit account-free projection. Original persisted
bytes and existing financial rounds are not rewritten by reads. A plan hash
and its round's execution hash are distinct identities. Stopping future entries
uses the plan/day gate; cancel/close controls act on the actual round scope.

This contract requires the matching shared SDK, Options service and UI release.
Source changes and unit tests do not establish deployed behavior or a fill.

Authorization code + PKCE S256 only, exact registered ASCII HTTPS redirect URI
(loopback HTTP exception), exact client/resource binding, one-use session-bound
consent nonce (5 minutes), code (2 minutes), opaque access token (15 minutes).
Refresh rotates atomically, with a 30-day idle and **90-day family absolute**
deadline. Parent refresh replay revokes the entire family including concurrent
children. Access expiry alone does not invalidate a valid refresh credential.
Revocation, changed identity/credentials/entitlements, corrupt/unavailable storage
fail closed. No positive token-authorization cache exists.
An observed owner/credential/binding mismatch durably revokes that family, even
if old configuration is restored later. The existing native binding/credential
versions are value-derived: a change and reversal that no request observes is
not an event-level revocation epoch. Explicit grant revocation is durable and is
the reliable administrative invalidation operation; this implementation does
not claim otherwise.

The same SQLite transaction checks current browser credential hash/generation
and creates the code. Credential consumption and rotation serialize across
processes. Codes, tokens and consent nonces are stored only as hashes. Raw
credentials, OAuth queries and verifiers must not be logged. Login/consent/error
pages use HTTP anti-framing CSP, X-Frame-Options and no-store headers. HTML login
and consent pages use `Referrer-Policy: strict-origin`: native form POSTs retain
their real Origin for the unchanged CSRF check, while the authorization URL's
path/query is never included in a Referer. Protocol/error responses and the 303
callback redirect remain `no-referrer`. Do not allow `Origin: null` to work around
the Fetch standard's `no-referrer` native-form behavior.
Only the signed-in consent page also includes the current, already validated
client callback origin in CSP `form-action`, because browsers enforce this
directive through the 303 navigation. The login page stays self-only. Callback
authority is safely serialized without wildcards, directives, path or query;
the server's exact registered redirect binding remains mandatory. CSP path
matching after redirects is not used as an authorization boundary.
The bundled nginx OAuth prefixes disable access logs; the bundled Uvicorn access
logger suppresses those URLs, and SDK request audits omit OAuth query fields.
Operators must apply equivalent redaction to any additional edge/proxy logging.

Runtime delegation captures sanitized identity and server-side Cloud forwarding
context from **one native state revision**. It never switches from validated owner
A to a separately re-read owner B, nor falls back to an environment session token.
The Gateway exchanges the validated Local token for the existing short-lived
internal credential; external tokens are never passed to internal services.

Every one of the 81 current tools has an explicit SDK scope mapping; unknown
tools, mutation notifications and batches fail closed. Native side effects,
not HTTP verbs, determine scopes: `save_plan` is execution-level; independent
drafts/templates/preparation remain preparation-level. `review_plan`,
`adopt_proposal` and `retire_unsent` additionally require account-admin because
their native chains can establish Risk/account activation state.

## Supported interoperability and limits

RFC 9728 protected-resource and RFC 8414 authorization-server discovery,
RFC 9207 issuer response, RFC 8707 resource binding, RFC 7636 S256 and RFC 7009
revocation are supported. DCR is bounded compatibility (10 registrations/minute
per direct peer, at most 1000 retained clients, safe abandoned-client reclamation).
CIMD is not fetched: there is no arbitrary metadata URL/SSRF surface. It is a
SHOULD in MCP 2026-07-28; deprecated DCR remains MAY, not a mandatory protocol.
No implicit flow, password OAuth grant, client secret flow or automatic scope
upgrade is implemented. Token errors use 400 `invalid_grant`; resource failures
use 401 `invalid_token` or 403 `insufficient_scope`.

Cloudflare 403/1010 is a separate edge policy issue. OAuth code cannot resolve or
bypass it. Real end-to-end connection still requires authorized deployment,
reachable discovery and the user's normal consent; no such rollout is implied.

Primary standards checked 2026-10-27:
- https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- https://www.rfc-editor.org/rfc/rfc9700.html
- https://www.rfc-editor.org/rfc/rfc9728.html

Tests are isolated HTTP/SQLite fixtures with mocked upstream transport only;
they never activate accounts, submit PAPER/live orders or create production grants.


## Authorization-page compatibility and safe diagnostics

The GET authorization endpoint ignores unrecognized extension parameters and
omits empty values, as required by RFC 6749 section 3.1. Parsing, field-count,
length and duplicate-parameter checks run before filtering. Ignored values are
not displayed, persisted in consent or used to select identity/permissions.
For authorization GET, empty optional scope is omitted and follows the displayed
initial-request policy (now all five capabilities by explicit user requirement);
it still grants nothing without a new consent. An explicit connect/read scope
remains limited to those capabilities. Required resource, registered callback, response type
and PKCE S256 checks are unchanged. Extra parameters do not enable OIDC,
implicit grants, remote metadata fetching or additional response modes.

The authorization GET is a cross-site browser navigation and does not require
an Origin header. Its Host must still match the explicit configured issuer.
Consent POST still requires the exact same Origin and current session-bound
one-use nonce. These different CSRF semantics must not be conflated.

Validation errors provide fixed `error_description` text without request values.
A 403 Host diagnostic points to canonical configuration/proxy forwarding; a 400
identifies malformed/duplicate parameters, client/callback mismatch, scope,
resource, response type or PKCE. Client and callback validity share one message.
For support, report that fixed description and HTTP status, not the full URL.
If the older release only returns `invalid_request`, report parameter names,
public redirect/resource/response_type/code_challenge_method/scope fields and
state/challenge lengths only. Never share code, verifier, cookie, token or state
values. A reproduced extension-parameter bug does not by itself prove the cause
of a particular deployed request. Cloudflare 1010 remains an independent edge
failure and must not be bypassed as an OAuth workaround.

Token requests also discard unrecognized extensions after form bounds and
uniqueness checks (RFC6749 section3.2), for both authorization-code and refresh
exchanges. Unknown issuer/audience aliases cannot replace the required explicit
canonical resource. Authorization-code exchange ignores a `scope` extension;
the code's confirmed scopes remain fixed. Refresh accepts omitted scope or the
same scope set (order-independent), compared atomically inside the existing
store transaction. Scope expansion is rejected without consuming the valid parent.
Strict-subset refresh downscoping is currently unsupported and returns
`invalid_scope` rather than ignoring the request and issuing a wider access token;
this record model shares access/refresh scopes, so a future downscope feature must
separate access-token scopes from the refresh token's original grant scopes.
Empty optional scope is omitted. Unsupported client-secret/assertion authentication
fields are recognized and rejected, not
silently treated as public-client authentication. PKCE, callback, client binding,
refresh rotation/replay and all native protections remain unchanged.

Dynamic registration discards metadata it does not understand (RFC7591 section2).
Supported redirect/auth/grant/response/client-name metadata retains its original
validation. JSON duplicate keys and malformed/oversized bodies are rejected before
filtering. Ignored metadata, including logo/JWK URLs or unsupported software
statements, is never fetched, persisted, displayed, or used to confer permissions.
This is limited to the OAuth registration contract, not other application JSON.
Revocation already ignores unknown token-type hints and searches both supported
token types while binding the token to its client (RFC7009 section2.1); that
behavior is covered by regression tests. No general revocation-parameter or
business-API allowlist was relaxed as part of this compatibility repair.


### Initial request policy versus existing authorization

`INITIAL_REQUEST_SCOPES` controls only discovery's initial scope request and the
initial request interpretation when scope is omitted (bounded by the client
ceiling). It does not preselect any optional checkbox. The SDK's `DEFAULT_SCOPES`
remains connect/read for minimum native admission; it is deliberately unchanged.
The initial 401 scope guidance and protected-resource metadata now offer the full
workflow in one user consent, while per-operation insufficient-scope challenges
still describe that operation's actual needs. This is an explicit product policy,
not a claim that the MCP specification requires maximum initial scopes.

DCR does not grant any scope. Consent/code/family records keep their exact scopes;
refresh copies the stored grant, not discovery defaults. Previously created
read-only pending consent and refresh families remain read-only. Different scopes
require a fresh authorization and explicit user selection. A client can still
initially request `local-options:connect local-options:read`; the consent page
shows all capabilities within current native and client policy, labels additional
permissions, and grants them only when the user explicitly selects them.
Native owner/tenant/license/permission/account/Risk checks remain mandatory even
after full consent, and the page/API does not add a per-order confirmation step.

## MCP discovery refusal diagnostics

OAuth success and MCP discovery are separate checks. The Gateway now writes a
bounded `local_mcp.request` event under logger `src.server.local_mcp_oauth`, even
when admission rejects the request before the inner audit/Options service runs.
It contains only the fixed MCP path, HTTP method class, allowlisted RPC method
class, HTTP status, fixed reason, bearer class and a server-generated diagnostic
request ID. The same ID is returned as `X-ATI-MCP-Request-Id`; it is not a client
or grant identifier. No request/response body, arbitrary RPC name, arguments,
query, credentials, user/tenant identity or caller-supplied request ID is logged.
Bearer class `local_oauth` identifies a token format, not successful verification.

Interpret the event, rather than treating every 403 as missing OAuth consent:

- `invalid_token`: token admission failed (or the initial unauthenticated challenge).
- `unrecognized_request`: malformed/unknown RPC envelope or an unmapped tool;
  granting more scopes cannot add a tool implementation.
- `insufficient_scope`: a recognized operation needs capabilities absent from
  this existing grant. Existing grants are never silently upgraded.
- `local_mcp_binding_required`, `eula_acceptance_required`, or
  `cloud_subscription_upgrade_required`: native binding/policy refused access;
  OAuth consent does not bypass it.
- `downstream_unauthorized` or `downstream_forbidden`: rejection happened after
  outer admission. Use the existing backend/service diagnostics to identify the
  internal hop, without disclosing signing secrets or token values.
- `authorization_unavailable`: temporary native identity/session-store failure.

This endpoint remains legacy MCP (`initialize` negotiation), not a claim of
2026 protocol support. A well-formed authenticated `server/discover` probe with
connect capability and native admission now receives HTTP 400 / JSON-RPC
`-32601`, without an OAuth insufficient-scope challenge. It is rejected locally:
no Options or business operation runs. The response lets dual-era clients take
the legacy fallback path rather than requesting more authorization for an
unimplemented protocol method. Modern-only clients are still unsupported;
client fallback behavior and a particular production failure require real
client evidence. Unknown business methods/tools, invalid envelopes, revoked or
expired tokens and missing native permissions remain rejected.

Regression coverage includes full synthetic OAuth → real Gateway middleware →
real Options discovery through in-process ASGI transports, plus a refusal matrix
and log-canary tests. These are not production grants or broker executions. A
passing fixture or a code update alone does not establish hosted-client access.



## Selectable consent and scope receipts

The browser offer, initial client request and actual grant are separate sets.
Per RFC 6749 section 3.3, the resource owner may explicitly select additional
permissions shown by this authorization server policy; the token response always
returns the exact granted `scope`. No optional permission is preselected, and
submitting a missing selection fails closed rather than restoring a default.
The mandatory `local-options:connect` allows protocol connection/discovery only;
read, preparation, trading and account-policy operations remain optional and
retain all independent native enforcement. Studio management scopes never belong
to this Local issuer/resource.

DCR now recognizes optional `scope` as a client permission ceiling, rejecting
unknown scopes or ceilings without connect. Omission keeps the existing Local
five-capability registration policy; registration grants nothing. An explicit
ceiling is never expanded by owner selection. The consent nonce binds the offered
set; approval atomically verifies the selected subset, the current native
capability set, active client and registered callback/ceiling. Old pending
consents without a broader offer cannot gain capabilities. Existing codes and
refresh families keep their stored selection and never inherit new defaults.
Cancellation consumes the nonce without issuing code or grant.
