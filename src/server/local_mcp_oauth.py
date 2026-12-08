"""Same-origin Local MCP OAuth over the existing Trading login identity."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import ipaddress
import json
import logging
from pathlib import Path
import re
import secrets
from time import monotonic
from uuid import uuid4
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from ati_shared_sdk.common.http_security import AuthenticatedUser, parse_authorization_header
from ati_shared_sdk.common.oauth_security import CHALLENGE, configured_origin, valid_redirect_uri
from ati_shared_sdk.common.options.oauth_scopes import DEFAULT_SCOPES, SCOPES, required_scopes
from . import local_mcp_protocol as protocol
from .local_mcp_policy import (available_scopes, mcp_enabled, ALL_SCOPES, RUNTIME_SCOPES, AUTOMATION_PATH, resource_policy, required_scopes as automation_scopes)
from .browser_sessions import (
    COOKIE_NAME,
    RefreshInvalid,
    SessionUnavailable,
    browser_eula_accepted,
    get_session_store,
)
from .license import get_license_manager
from .local_mcp_store import (
    DEFAULT_GRANT_DURATION, GRANT_DURATIONS, LocalMCPStore, RefreshScopeInvalid, hashed,
)

MCP_PATH = "/options-api/v1/mcp"
OAUTH_PATH = "/api/auth/mcp/oauth"
PRM_PATH = "/.well-known/oauth-protected-resource/options-api/v1/mcp"
# Product opt-in request policy only; DEFAULT_SCOPES remains the native minimum.
# Discovery never grants capabilities or upgrades existing consented records.
INITIAL_REQUEST_SCOPES = SCOPES
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}
router = APIRouter(tags=["local-mcp-oauth"])
LOGGER = logging.getLogger(__name__)
AUTOMATION_AUTH_TIMEOUT = 10
_MCP_DIAGNOSTIC_METHODS = frozenset({
    "initialize", "notifications/initialized", "ping", "tools/list", "tools/call",
    "resources/list", "resources/read", "resources/templates/list", "prompts/list",
    "server/discover",
})
_MCP_DIAGNOSTIC_REASONS = frozenset({
    "invalid_token", "insufficient_scope", "unrecognized_request", "protocol_not_supported", "operation_not_consented", "optional_product_unavailable",
    "local_mcp_binding_required", "eula_acceptance_required",
    "cloud_subscription_upgrade_required", "authorization_unavailable", "login_required",
    "local_mcp_oauth_unconfigured", "request_too_large", "downstream_unauthorized",
    "authorization_timeout", "internal_error", "tool_timeout", "tool_error",
})


class OAuthAccessLogFilter(logging.Filter):
    """Suppress protocol-bearing URLs in the bundled Uvicorn access logger."""

    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = args[2].split("?", 1)[0]
            if path.startswith(("/api/auth/mcp/", "/auth/mcp/")):
                return False
        return True


_ACCESS_LOG_FILTER = OAuthAccessLogFilter()


def protect_access_logs():
    logging.getLogger("uvicorn.access").addFilter(_ACCESS_LOG_FILTER)


def origin(request):
    try:
        settings = request.app.state.settings
        explicit = getattr(settings, "options_mcp_public_origin", "")
        if explicit:
            return configured_origin(explicit)
        # Local installations need no second URL setting. Keep the external
        # port, and never use arbitrary Origin/Forwarded headers as an issuer.
        current = configured_origin(str(request.url.replace(path="", query="", fragment="")).rstrip("/"))
        allowed = set(getattr(settings, "browser_auth_allowed_origins", ()) or ())
        if urlsplit(current).hostname not in {"localhost", "127.0.0.1", "::1"} and current not in allowed:
            raise ValueError("untrusted_mcp_origin")
        return current
    except ValueError:
        raise HTTPException(
            503, detail={"code": "local_mcp_oauth_unconfigured"}, headers=SECURITY_HEADERS
        ) from None


def store(request):
    value = getattr(request.app.state, "local_mcp_store", None)
    if value is None:
        value = LocalMCPStore(get_session_store(request.app))
        request.app.state.local_mcp_store = value
    return value


def fail(code, *, status=400, description=None):
    body = {"error": code}
    if description is not None:
        body["error_description"] = description
    return JSONResponse(body, status_code=status, headers=SECURITY_HEADERS)


def challenge(request, scopes=INITIAL_REQUEST_SCOPES, *, status=401, code="invalid_token", diagnostic_reason=None):
    request.state.local_mcp_diagnostic_reason = diagnostic_reason or code
    issuer = origin(request)
    metadata_path = "/.well-known/oauth-protected-resource" + AUTOMATION_PATH if request.url.path == AUTOMATION_PATH else PRM_PATH
    if request.url.path == AUTOMATION_PATH and scopes is INITIAL_REQUEST_SCOPES:
        scopes = RUNTIME_SCOPES[:3]
    headers = {
        **SECURITY_HEADERS,
        "WWW-Authenticate": f'Bearer error="{code}", resource_metadata="{issuer}{metadata_path}", scope="{" ".join(sorted(scopes))}"',
    }
    return JSONResponse({"error": code}, status_code=status, headers=headers)


def exact_origin(request):
    if (
        request.headers.get("origin") != origin(request)
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise HTTPException(403, detail={"code": "csrf_rejected"}, headers=SECURITY_HEADERS)


def unique_form(raw):
    if len(raw) > 16384:
        raise ValueError("invalid_request")
    values = {}
    for key, value in parse_qsl(raw, keep_blank_values=True, max_num_fields=30, errors="strict"):
        if key in values or len(value) > 4096:
            raise ValueError("invalid_request")
        values[key] = value
    return values


def unique_json_object(pairs):
    """Reject ambiguous registration JSON before ignoring unsupported metadata."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("invalid_client_metadata")
        value[key] = item
    return value


async def form(request):
    if (
        request.headers.get("content-type", "").split(";")[0].strip()
        != "application/x-www-form-urlencoded"
    ):
        raise ValueError("invalid_request")
    raw = await request.body()
    if len(raw) > 16384:
        raise ValueError("invalid_request")
    return unique_form(raw.decode("utf-8", errors="strict"))


async def binding(request):
    capture = getattr(request.state, "local_mcp_capture", None)
    if capture is None:
        try:
            capture = await asyncio.to_thread(
                get_license_manager(request).delegated_authorization_context
            )
        except Exception:
            # Retryable native identity read failure, never a grant revocation
            # or permission to reuse an earlier observation.
            raise SessionUnavailable("Native authorization unavailable") from None
        request.state.local_mcp_capture = capture
        request.state.request_license_snapshot = capture["snapshot"]
    snapshot = capture["snapshot"]
    # OAuth consent is bound to this installation and the local login. Studio
    # pairing is a separate credential, captured above only for Cloud tools.
    install_id = str(snapshot.get("install_id") or "")
    if not install_id:
        raise SessionUnavailable("Local installation identity unavailable")
    lease = snapshot.get("runtime_lease") or {}
    return {"install_id": install_id,
        "environment_id": snapshot.get("environment_id"),
        "user_id": lease.get("user_id"), "tenant_id": lease.get("tenant_id")}



async def native_admission(request, scopes, username):
    if not set(scopes).issubset(available_scopes()):
        raise HTTPException(403, detail={"code": "MCP_CAPABILITY_UNAVAILABLE"})
    if not await asyncio.to_thread(browser_eula_accepted, request.app, username):
        raise HTTPException(
            403, detail={"code": "eula_acceptance_required"}, headers=SECURITY_HEADERS
        )


async def allowed_capabilities(request, username):
    """Native policy snapshot before an atomic credential write, never after it."""
    await native_admission(request, (), username)
    return available_scopes()


async def browser_subject(request):
    try:
        return await asyncio.to_thread(
            get_session_store(request.app).authenticate_cookie,
            request.cookies.get(COOKIE_NAME),
            request.app.state.settings,
        )
    except RefreshInvalid:
        return None


def redirect(values, fields):
    parts = urlsplit(values["redirect_uri"])
    query = list(fields.items())
    query.append(("iss", values["issuer"]))
    if "state" in values:
        query.append(("state", values["state"]))
    combined = parts.query + ("&" if parts.query else "") + urlencode(query)
    return RedirectResponse(
        urlunsplit((parts.scheme, parts.netloc, parts.path, combined, "")),
        status_code=303,
        headers=SECURITY_HEADERS,
    )


def callback_form_source(redirect_uri):
    """Serialize only the already registered callback origin into a CSP source.

    Never interpolate arbitrary netloc/path/query as CSP. Redirect paths still
    require the server's exact binding; CSP ignores paths after a redirect.
    """
    if not valid_redirect_uri(redirect_uri):
        raise ValueError("invalid_callback_origin")
    parts = urlsplit(redirect_uri)
    host = parts.hostname
    if not host or "%" in host:
        raise ValueError("invalid_callback_origin")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9.])?", host, re.IGNORECASE):
            raise ValueError("invalid_callback_origin") from None
        authority = host
    else:
        authority = f"[{address.compressed}]" if address.version == 6 else address.compressed
    if parts.port is not None:
        authority += ":" + str(parts.port)
    return parts.scheme + "://" + authority


_PAGE_CSS = Path(__file__).with_name("local_mcp_oauth.css").read_text(encoding="utf-8")
_PERMISSIONS_SCRIPT = """
const optional = Array.from(document.querySelectorAll('.permission input[type=checkbox]:not(:disabled)'));
const count = document.getElementById('permission-count');
const selectAll = document.getElementById('select-all');
const clear = document.getElementById('clear-all');
function updateSelection() {
  const selected = optional.filter(input => input.checked).length;
  count.textContent = selected + ' of ' + optional.length + ' optional permissions selected';
  selectAll.disabled = selected === optional.length;
  clear.disabled = selected === 0;
}
document.getElementById('permission-tools').hidden = optional.length === 0;
for (const input of optional) input.addEventListener('change', updateSelection);
selectAll.addEventListener('click', () => { optional.forEach(input => { input.checked = true; }); updateSelection(); });
clear.addEventListener('click', () => { optional.forEach(input => { input.checked = false; }); updateSelection(); });
updateSelection();
"""


def page(title, content, *, script="", callback_source=None, sign_in=False):
    nonce = secrets.token_urlsafe(18)
    form_sources = "'self'" + (" " + callback_source if callback_source else "")
    headers = {
        **SECURITY_HEADERS,
        # Native form POSTs use Origin: null under no-referrer (Fetch section 3.2).
        # Preserve the canonical Origin without leaking authorization URL queries.
        # Redirects, errors and protocol responses retain no-referrer.
        "Referrer-Policy": "strict-origin",
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action {form_sources}",
    }
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>"
        + html.escape(title)
        + f"</title><style>{_PAGE_CSS}</style></head><body>"
        + ('<main class="panel sign-in">' if sign_in else '<main class="panel">')
        + '<header class="page-heading"><span class="brand">ATI Trading System</span><h1>'
        + html.escape(title)
        + "</h1></header>"
        + content
        + "</main>"
        + (f'<script nonce="{nonce}">{script}</script>' if script else "")
        + "</body></html>"
    )
    return HTMLResponse(body, headers=headers)


@router.get("/.well-known/oauth-protected-resource" + AUTOMATION_PATH)
@router.get(PRM_PATH)
@router.get("/.well-known/oauth-protected-resource")
async def protected_resource(request: Request):
    issuer = origin(request)
    return JSONResponse(
        dict(
            resource=issuer + (AUTOMATION_PATH if request.url.path.endswith(AUTOMATION_PATH) else MCP_PATH),
            authorization_servers=[issuer],
            scopes_supported=[scope for scope in (ALL_SCOPES if request.url.path.endswith(AUTOMATION_PATH) else INITIAL_REQUEST_SCOPES) if scope in available_scopes()],
            bearer_methods_supported=["header"],
        ),
        headers=SECURITY_HEADERS,
    )


@router.get("/.well-known/oauth-authorization-server")
async def authorization_metadata(request: Request):
    issuer = origin(request)
    return JSONResponse(
        dict(
            issuer=issuer,
            authorization_endpoint=issuer + OAUTH_PATH + "/authorize",
            token_endpoint=issuer + OAUTH_PATH + "/token",
            registration_endpoint=issuer + OAUTH_PATH + "/register",
            revocation_endpoint=issuer + OAUTH_PATH + "/revoke",
            scopes_supported=[scope for scope in ALL_SCOPES if scope in available_scopes()],
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            token_endpoint_auth_methods_supported=["none"],
            code_challenge_methods_supported=["S256"],
            authorization_response_iss_parameter_supported=True,
        ),
        headers=SECURITY_HEADERS,
    )


@router.post(OAUTH_PATH + "/register", status_code=201)
async def register(request: Request):
    origin(request)
    try:
        raw = await request.body()
        if len(raw) > 16384:
            raise ValueError()
        data = json.loads(raw, object_pairs_hook=unique_json_object)
        if not isinstance(data, dict):
            raise ValueError()
        # RFC 7591 section 2: unsupported metadata is discarded, never fetched,
        # rendered or persisted. Known redirect/auth/grant metadata stays strict.
        data = {
            key: value
            for key, value in data.items()
            if key
            in {
                "client_name",
                "redirect_uris",
                "grant_types",
                "response_types",
                "token_endpoint_auth_method",
                "scope",
            }
        }
        if (
            not isinstance(data.get("client_name", ""), str)
            or len(data.get("client_name", "")) > 191
        ):
            raise ValueError()
        uris = data.get("redirect_uris")
        if (
            not isinstance(uris, list)
            or not 1 <= len(uris) <= 8
            or any(
                not isinstance(x, str) or len(x) > 2048 or not valid_redirect_uri(x) for x in uris
            )
            or len(set(uris)) != len(uris)
            or data.get("response_types", ["code"]) != ["code"]
            or data.get("token_endpoint_auth_method", "none") != "none"
            or not isinstance(data.get("grant_types", []), list)
            or set(data.get("grant_types", ["authorization_code", "refresh_token"]))
            - {"authorization_code", "refresh_token"}
        ):
            raise ValueError()
        if any(
            set(dict(parse_qsl(urlsplit(x).query)))
            & {"code", "state", "iss", "error", "error_description", "error_uri"}
            for x in uris
        ):
            raise ValueError()
        client_scopes = data.get("scope", " ".join(ALL_SCOPES))
        if not isinstance(client_scopes, str):
            raise ValueError()
        client_scopes = list(dict.fromkeys(client_scopes.split()))
        if not {"local-options:connect", "local-runtime:connect"}.intersection(client_scopes) or set(client_scopes) - set(ALL_SCOPES):
            raise ValueError()
        metadata = dict(
            client_name=data.get("client_name") or "MCP client",
            scope=" ".join(client_scopes),
            redirect_uris=uris,
            response_types=["code"],
            grant_types=["authorization_code", "refresh_token"],
            token_endpoint_auth_method="none",
        )
        result = await asyncio.to_thread(
            store(request).register,
            metadata,
            peer=hashed(request.client.host if request.client else "unknown"),
        )
        result.pop("status", None)
        return JSONResponse(result, status_code=201, headers=SECURITY_HEADERS)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return fail("invalid_client_metadata")


@router.get(OAUTH_PATH + "/authorize")
async def authorize(request: Request):
    issuer = origin(request)
    if request.headers.get("host", "").lower() != urlsplit(issuer).netloc:
        return fail(
            "invalid_request",
            status=403,
            description="Authorization request Host must match the configured issuer.",
        )
    try:
        parsed = unique_form(request.url.query)
    except (ValueError, TypeError, UnicodeError):
        return fail(
            "invalid_request",
            description="Authorization parameters are malformed, repeated or too large.",
        )
    # RFC 6749 section 3.1: ignore unrecognized parameters and treat empty
    # values as omitted. Parse/size/duplicate checks happen FIRST. Extensions
    # cannot alter trusted issuer/scopes or enter persisted consent values.
    values = {
        key: value
        for key, value in parsed.items()
        if value != ""
        and key
        in {
            "response_type",
            "client_id",
            "redirect_uri",
            "scope",
            "resource",
            "code_challenge",
            "code_challenge_method",
            "state",
        }
    }
    client = await asyncio.to_thread(store(request).client, values.get("client_id", ""))
    if client is None or values.get("redirect_uri") not in client["redirect_uris"]:
        return fail(
            "invalid_request",
            description="Client registration or redirect_uri is invalid.",
        )
    try:
        callback_source = callback_form_source(values["redirect_uri"])
    except ValueError:
        return fail("invalid_request", description="Registered callback origin is unsupported.")
    client_allowed = set(client.get("scope", " ".join(SCOPES)).split())
    resource_scopes, connect_scope = resource_policy(values.get("resource"), issuer)
    if not resource_scopes:
        return fail("invalid_request", description="resource must match the canonical MCP resource.")
    initial = [scope for scope in resource_scopes if scope in client_allowed]
    scopes = list(dict.fromkeys(values.get("scope", " ".join(initial)).split()))
    if (
        not scopes
        or set(scopes) - set(resource_scopes)
        or set(scopes) - client_allowed
        or connect_scope not in scopes
    ):
        return fail(
            "invalid_request",
            description="Requested scope is unsupported or missing " + connect_scope + ".",
        )
    if not resource_policy(values.get("resource"), issuer)[0]:
        return fail(
            "invalid_request",
            description="resource must match the canonical MCP resource.",
        )
    if values.get("response_type") != "code":
        return fail("invalid_request", description="Only response_type=code is supported.")
    if values.get("code_challenge_method") != "S256" or not CHALLENGE.fullmatch(
        values.get("code_challenge", "")
    ):
        return fail(
            "invalid_request",
            description="A valid PKCE S256 code_challenge is required.",
        )
    session = await browser_subject(request)
    if session is None:
        return page(
            "Sign in to ATI Trading",
            '<p class="muted">Use your existing Local Trading account. You can review the requested permissions after signing in.</p>'
            '<form id="login" class="stack"><label class="field">Username <input id="username" autocomplete="username" required></label>'
            '<label class="field">Password <input id="password" type="password" autocomplete="current-password" required></label>'
            '<p id="error" role="alert"></p><div class="actions"><button class="primary" type="submit">Sign in</button></div></form>',
            sign_in=True,
            script="""
document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const p=document.getElementById('password');try{const r=await fetch('/api/login',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-ATI-Client':'browser'},body:JSON.stringify({username:document.getElementById('username').value,password:p.value})});p.value='';if(r.ok)location.reload();else document.getElementById('error').textContent='Sign in failed. Check your existing Trading credentials.';}catch{p.value='';document.getElementById('error').textContent='Trading sign in is temporarily unavailable.';}});
""",
        )
    bound = await binding(request)
    allowed = await allowed_capabilities(request, session.username)
    # RFC 6749 section 3.3: explicit resource-owner selection may differ
    # from the initial request, within this resource and client policy ceiling.
    # The exact selection is returned in the token response's scope field.
    offered = [scope for scope in resource_scopes if scope in allowed and scope in client_allowed]
    from .operation_registry import offered_ceiling
    offered_operations=await offered_ceiling(request,offered,values['resource'])
    values.update(issuer=issuer, scopes=scopes, offeredScopes=offered,offeredOperationIds=sorted(offered_operations.values()))
    csrf = await asyncio.to_thread(
        store(request).consent,
        session,
        values,
        bound,
        request.app.state.settings,
        request.cookies.get(COOKIE_NAME),
    )
    labels = {
        "connect": "Connect and discover tools",
        "read": "Read account mode and owned observations",
        "prepare": "Import research and prepare non-executing drafts",
        "trade": "Create, start, change or stop native trading plans and orders",
        "research": "Run local historical backtests and simulations; no orders or Studio credits",
        "execute": "Start or stop native deployments within existing Risk controls",
        "admin": "Change the native broker connection configuration",
        "account-admin": "Activate server-configured account policy and manage native limits and privileged Risk controls",
        "local-runtime:read": "Read native observations and Audit diagnostics",
        "local-runtime:prepare": "Import research, prepare non-executing drafts and mark handled Audit groups Done",
    }
    body = (
        "<p><strong>"
        + html.escape(client["client_name"])
        + "</strong> is requesting access for <strong>"
        + html.escape(session.username)
        + '</strong>.</p><p class="muted">Select the optional permissions to grant this client.</p>'
        + '<form class="stack" method="post" action="'
        + OAUTH_PATH
        + '/authorize"><input type="hidden" name="csrf" value="'
        + html.escape(csrf)
        + '"><fieldset><legend>Available permissions</legend>'
        + '<div class="permission-tools" id="permission-tools" hidden><output id="permission-count" aria-live="polite"></output>'
        + '<div class="actions"><button class="secondary" type="button" id="select-all">Select all optional</button>'
        + '<button class="secondary" type="button" id="clear-all">Clear optional</button></div></div>'
        + '<div class="permissions">'
    )
    for scope in offered:
        required = scope == connect_scope
        body += (
            '<label class="permission"><input type="checkbox" name="scope_'
            + html.escape(scope)
            + '" value="1"'
            + (" checked disabled" if required else "")
            + '><span class="permission-text"><strong>'
            + html.escape(scope.split(":")[0] + ": " + labels.get(scope, labels[scope.split(":")[1]]))
            + '</strong><small>'
            + ("Required to connect" if required else "Optional")
            + (
                " — requested by client"
                if scope in scopes
                else " — additional permission; only granted if selected"
            )
            + "</small><code>"
            + html.escape(scope)
            + "</code></span></label>"
        )
        if required:
            body += '<input type="hidden" name="scope_' + html.escape(connect_scope) + '" value="1">'
    body += (
        '</div></fieldset><details><summary>Current operations ('+str(len(offered_operations))+')</summary><ul>'+''.join('<li>'+html.escape(name)+'</li>' for name in sorted(offered_operations))+'</ul><p>Only the displayed operation contracts are included. New or expanded tools require fresh authorization.</p></details><dl class="endpoints"><dt>MCP resource</dt><dd><code>'
        + html.escape(values["resource"])
        + "</code></dd><dt>Client callback</dt><dd><code>"
        + html.escape(values["redirect_uri"])
        + '</code></dd></dl><p class="muted">The selected permissions operate within your existing account and risk controls. Authorization grants the client access to the selected tools.</p>'
    )
    if set(offered) & {"local-options:trade", "local-options:account-admin", "local-runtime:execute", "local-runtime:admin"}:
        body += (
            '<p class="notice"><strong>Trading and account-policy permissions available.</strong> '
            "These capabilities can submit, change or cancel orders and activate account policy "
            "within existing native permissions. They are not granted until you authorize this "
            "displayed request. An existing read-only connection is not upgraded automatically.</p>"
        )
    duration_options = "".join(
        f'<option value="{value}"{" selected" if value == DEFAULT_GRANT_DURATION else ""}>{label}</option>'
        for value, label in GRANT_DURATIONS.items()
    )
    body += (
        '<div class="grant-settings"><label class="field" for="grant-duration">Authorization duration'
        '<select name="grant_duration" id="grant-duration" aria-describedby="grant-duration-help">'
        + duration_options
        + '</select></label><small id="grant-duration-help">Maximum time this client may stay authorized. '
        'After it expires, the client needs a new authorization.</small></div>'
    )
    body += (
        '<div class="actions"><button class="secondary" type="submit" name="decision" value="deny">Cancel authorization</button>'
        '<button class="primary" type="submit" name="decision" value="approve">Authorize selected capabilities</button></div></form>'
    )
    # Chromium also applies form-action to the 303 callback navigation. Allow
    # only this validated client's origin, never all registered clients/URLs.
    return page("Authorize ATI Local MCP" if values["resource"].endswith(AUTOMATION_PATH) else "Authorize Local Options MCP",
        body, script=_PERMISSIONS_SCRIPT, callback_source=callback_source)


@router.post(OAUTH_PATH + "/authorize")
async def decide(request: Request):
    exact_origin(request)
    try:
        values = await form(request)
        scope_fields = {"scope_" + scope for scope in ALL_SCOPES}
        duration = values.get("grant_duration", DEFAULT_GRANT_DURATION)
        if (
            not {"csrf", "decision"}.issubset(values)
            or set(values) - {"csrf", "decision", "grant_duration"} - scope_fields
            or values["decision"] not in {"approve", "deny"}
            or duration not in GRANT_DURATIONS
            or any(values[key] != "1" for key in scope_fields & values.keys())
        ):
            raise ValueError()
        session = await browser_subject(request)
        if session is None:
            return fail("login_required", status=401)
        bound = await binding(request)
        allowed = await allowed_capabilities(request, session.username)
        # Selection is untrusted: the store intersects no permissions silently and
        # validates it against the bound offer and current native capabilities.
        result = await asyncio.to_thread(
            store(request).decide,
            values["csrf"],
            session,
            bound,
            request.app.state.settings,
            values["decision"] == "approve",
            request.cookies.get(COOKIE_NAME),
            allowed,
            [scope for scope in ALL_SCOPES if "scope_" + scope in values],
            duration,
        )
        if result is None:
            return fail("invalid_request")
        consent, code = result
        return redirect(consent, {"code": code} if code else {"error": "access_denied"})
    except (ValueError, UnicodeError):
        return fail("invalid_request")


@router.post(OAUTH_PATH + "/token")
async def token(request: Request):
    issuer = origin(request)
    try:
        parsed = await form(request)
        # Alternative client authentication is recognized but unsupported,
        # not a harmless unknown parameter. Code-grant scope is fixed by the
        # stored consent; refresh scope is validated atomically by the store.
        if any(
            parsed.get(key)
            for key in ("client_secret", "client_assertion", "client_assertion_type")
        ):
            return fail("invalid_request")
        # RFC 6749 section 3.2: bounds/duplicates are checked by form() first.
        values = {
            key: value
            for key, value in parsed.items()
            if value != ""
            and key
            in {
                "grant_type",
                "client_id",
                "resource",
                "code",
                "redirect_uri",
                "code_verifier",
                "refresh_token",
            }
        }
        if parsed.get("grant_type") == "refresh_token" and parsed.get("scope"):
            values["scope"] = parsed["scope"]
        if not values.get("client_id") or not resource_policy(values.get("resource"), issuer)[0]:
            return fail("invalid_target")
        if values.get("grant_type") not in {"authorization_code", "refresh_token"}:
            return fail("unsupported_grant_type")
        bound = await binding(request)
        allowed = await allowed_capabilities(request, request.app.state.settings.admin_username)
        result = await asyncio.to_thread(
            store(request).exchange, values, bound, request.app.state.settings, issuer, allowed
        )
        if result is None:
            return fail("invalid_grant")
        return JSONResponse(result, headers=SECURITY_HEADERS)
    except RefreshScopeInvalid:
        return fail("invalid_scope")
    except (ValueError, UnicodeError):
        return fail("invalid_request")


@router.post(OAUTH_PATH + "/revoke")
async def revoke(request: Request):
    origin(request)
    try:
        values = await form(request)
        if set(values) - {"token", "client_id", "token_type_hint"} or not values.get("client_id"):
            raise ValueError()
        await asyncio.to_thread(store(request).revoke, values.get("token", ""), values["client_id"])
        if (hub:=getattr(request.app.state,'websocket_hub',None)) is not None:
            await hub.broadcast('automation.catalog.changed',{})
        return Response(status_code=200, headers=SECURITY_HEADERS)
    except (ValueError, UnicodeError):
        return fail("invalid_request")


@router.get("/api/auth/mcp/grants")
async def grants(request: Request, offset: int = 0, limit: int = 100):
    origin(request)
    session = await browser_subject(request)
    if session is None:
        return fail("login_required", status=401)
    if offset < 0 or not 1 <= limit <= 100:
        return fail("invalid_request")
    items = await asyncio.to_thread(store(request).grants, session.username, offset, limit + 1)
    return JSONResponse(
        {"items": items[:limit], "nextOffset": offset + limit if len(items) > limit else None},
        headers=SECURITY_HEADERS,
    )


@router.post("/api/auth/mcp/grants/{family}/revoke")
async def revoke_grant(family: str, request: Request):
    exact_origin(request)
    if request.headers.get("x-ati-csrf") != "1":
        return fail("csrf_rejected", status=403)
    session = await browser_subject(request)
    if session is None:
        return fail("login_required", status=401)
    await asyncio.to_thread(store(request).revoke_grant, family, session.username)
    if (hub:=getattr(request.app.state,'websocket_hub',None)) is not None:
        await hub.broadcast('automation.catalog.changed',{})
    return Response(status_code=204, headers=SECURITY_HEADERS)


async def authenticate(request, token):
    issuer = origin(request)
    if (
        not token.startswith("lmcp_")
        or token.startswith(("lmcp_refresh_", "lmcp_code_"))
        or len(token) > 256
    ):
        return challenge(request)
    bound = await binding(request)
    grant = await asyncio.to_thread(
        store(request).verify, token, bound, request.app.state.settings, issuer, issuer + request.url.path
    )
    if grant is None:
        return challenge(request)
    unified = request.url.path == AUTOMATION_PATH
    unsupported_discovery = False
    unknown_modern_method = False
    payload = None
    if request.method == "POST":
        raw = await request.body()
        if len(raw) > 1024 * 1024:
            request.state.local_mcp_diagnostic_reason = "request_too_large"
            return fail("request_too_large", status=413)
        try:
            payload = json.loads(raw)
            method = payload.get("method") if isinstance(payload, dict) else None
            request.state.local_mcp_diagnostic_method = (
                method if isinstance(method, str) and method in _MCP_DIAGNOSTIC_METHODS
                else "unknown" if isinstance(method, str) else "invalid"
            )
            modern = unified and protocol.is_modern(request, payload)
            if modern:
                request.state.local_mcp_modern = True
                if error := protocol.validate(request, payload):
                    request.state.local_mcp_diagnostic_reason = "protocol_not_supported"
                    return error
                unknown_modern_method = method not in protocol.CONNECT_METHODS and method != 'tools/call'
            needed = automation_scopes(payload) if unified else required_scopes(payload)
            if unified and method == 'tools/call':
                from .local_automation import TOOL_SCOPES
                from ati_shared_sdk.common.options.oauth_scopes import TOOL_SCOPES as option_tools

                params = payload.get('params')
                name = params.get('name') if isinstance(params, dict) else None
                if isinstance(name, str) and (name in TOOL_SCOPES or name in option_tools):
                    request.state.local_mcp_diagnostic_tool = name
            unsupported_discovery = (
                not modern and isinstance(payload, dict) and payload.get("jsonrpc") == "2.0"
                and method == "server/discover" and type(payload.get("id")) in (str, int)
                and isinstance(payload.get("params", {}), dict)
            )
            if unsupported_discovery or unknown_modern_method:
                # Protocol errors still require their endpoint's connect grant.
                needed = frozenset({"local-runtime:connect" if unified else "local-options:connect"})
        except (ValueError, UnicodeError):
            request.state.local_mcp_diagnostic_method = "invalid"
            needed = None
    else:
        needed = frozenset({"local-runtime:connect" if request.url.path == AUTOMATION_PATH else "local-options:connect"})
    if needed is None or not needed.issubset(grant["scopes"]):
        if request.url.path == AUTOMATION_PATH:
            from .local_automation_state import audit
            safe_name = getattr(request.state, 'local_mcp_diagnostic_tool', 'unrecognized_request')
            await asyncio.to_thread(audit, request.app, grant["username"], safe_name, "insufficient_scope", getattr(request.state, "local_mcp_request_id", uuid4().hex))
        return challenge(
            request, needed or {"local-runtime:connect" if request.url.path == AUTOMATION_PATH else "local-options:connect"}, status=403, code="insufficient_scope",
            diagnostic_reason="unrecognized_request" if needed is None else "insufficient_scope",
        )
    if isinstance(payload,dict) and payload.get('method')=='tools/call':
        from .operation_registry import operations, product_rights, permitted_operation
        name=payload.get('params',{}).get('name')
        operation = operations().get(name) if isinstance(name, str) else None
        if operation is None or operation['id'] not in grant.get('consentedOperationIds', ()):
            return challenge(request,needed,status=403,code='insufficient_scope',diagnostic_reason='operation_not_consented')
        if operation['module']=='copilot' and not permitted_operation(operation,await product_rights(request)):
            return challenge(request,needed,status=403,code='insufficient_scope',diagnostic_reason='optional_product_unavailable')
    request.state.local_mcp_diagnostic_phase = 'native_admission'
    await native_admission(request, needed, grant["username"])
    if unknown_modern_method:
        request.state.local_mcp_diagnostic_reason = "protocol_not_supported"
        return protocol.unknown_method(payload)
    if unsupported_discovery:
        request.state.local_mcp_diagnostic_reason = "protocol_not_supported"
        return JSONResponse(
            {"jsonrpc": "2.0", "id": payload["id"],
             "error": {"code": -32601, "message": "Method not found; this endpoint uses initialize."}},
            status_code=400, headers=SECURITY_HEADERS,
        )
    request.state.user = AuthenticatedUser(
        grant["username"],
        tuple(grant["roles"]),
        datetime.fromtimestamp(grant["issued"], timezone.utc),
        datetime.fromtimestamp(grant["expires"], timezone.utc),
    )
    request.state.auth_error = None
    request.state.local_mcp_oauth = grant
    return None


class LocalMCPAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path not in {MCP_PATH, AUTOMATION_PATH}:
            return await self._dispatch(request, call_next)
        # Always server-generated, never a token/client identifier supplied in
        # headers. The outer layer observes refusals before inner audit runs.
        request_id = uuid4().hex
        request.state.local_mcp_request_id = request_id
        request.state.local_mcp_diagnostic_phase = 'admission'
        started = monotonic()
        bearer = parse_authorization_header(request.headers.get("authorization"))
        auth_class = "local_oauth" if bearer and bearer.startswith("lmcp_") else "other" if bearer else "none"
        status = 500
        try:
            try:
                response = await self._dispatch(request, call_next)
            except ClientDisconnect:
                if request.url.path != AUTOMATION_PATH:
                    raise
                response = Response(status_code=499)
            except Exception as error:
                if request.url.path != AUTOMATION_PATH:
                    raise
                request.state.local_mcp_diagnostic_reason = 'internal_error'
                request.state.local_mcp_diagnostic_exception = type(error).__name__
                response = JSONResponse({'detail': {'code': 'MCP_INTERNAL_ERROR', 'requestId': request_id}},
                                        status_code=500, headers=SECURITY_HEADERS)
            status = response.status_code
            response.headers["X-ATI-MCP-Request-Id"] = request_id
            return response
        finally:
            reason = getattr(request.state, "local_mcp_diagnostic_reason", None)
            if not isinstance(reason, str) or reason not in _MCP_DIAGNOSTIC_REASONS:
                reason = "ok" if status < 400 else "downstream_forbidden" if status == 403 else "request_failed"
            method = getattr(request.state, "local_mcp_diagnostic_method", "unread")
            if not isinstance(method, str) or (method not in _MCP_DIAGNOSTIC_METHODS and method not in {"unread", "unknown", "invalid"}):
                method = "unknown"
            http_method = request.method if request.method in {"GET", "POST", "DELETE", "OPTIONS", "HEAD"} else "other"
            # Do not log arbitrary RPC names, ids, arguments, headers, query,
            # identity, credentials, grants or response bodies.
            LOGGER.info(
                "local_mcp.request path=%s http_method=%s rpc_method=%s http_status=%s reason=%s auth_class=%s request_id=%s "
                "phase=%s tool=%s elapsed_ms=%d exception_type=%s tool_status=%s audit_status=%s modern_protocol=%s",
                request.url.path, http_method, method, status, reason, auth_class, request_id,
                request.state.local_mcp_diagnostic_phase, getattr(request.state, 'local_mcp_diagnostic_tool', '-'),
                (monotonic() - started) * 1000, getattr(request.state, 'local_mcp_diagnostic_exception', '-'),
                getattr(request.state, 'local_mcp_tool_status', '-'), getattr(request.state, 'local_mcp_audit_status', '-'),
                getattr(request.state, 'local_mcp_modern', False),
            )

    async def _dispatch(self, request, call_next):
        token = parse_authorization_header(request.headers.get("authorization"))
        path = request.url.path
        disabled_path = (
            path in {MCP_PATH, AUTOMATION_PATH}
            or path.startswith("/.well-known/oauth-")
            or path in {OAUTH_PATH + suffix for suffix in ("/register", "/authorize", "/token")}
            or path in {OAUTH_PATH.removeprefix("/api") + suffix for suffix in ("/register", "/authorize", "/token")}
        )
        if disabled_path and not mcp_enabled():
            return JSONResponse({"detail": {"code": "MCP_DISABLED"}}, status_code=410, headers=SECURITY_HEADERS)
        oauth_path = path.startswith(("/api/auth/mcp/", "/auth/mcp/", "/.well-known/oauth-"))
        try:
            if path in {MCP_PATH,AUTOMATION_PATH} and request.headers.get('origin'):
                allowed_origins={origin(request),*request.app.state.settings.browser_auth_allowed_origins}
                if request.headers['origin'] not in allowed_origins:
                    return fail('origin_rejected',status=403)
            if path == AUTOMATION_PATH and request.method != "OPTIONS" and (not token or not token.startswith("lmcp_")):
                return challenge(request)
            if request.method != "OPTIONS" and token and token.startswith("lmcp_"):
                if path not in {MCP_PATH, AUTOMATION_PATH}:
                    return fail("invalid_token", status=401)
                if path == AUTOMATION_PATH and request.method == 'POST':
                    deadline = asyncio.timeout(AUTOMATION_AUTH_TIMEOUT)
                    try:
                        async with deadline:
                            denied = await authenticate(request, token)
                    except TimeoutError:
                        if not deadline.expired():
                            raise
                        request.state.local_mcp_diagnostic_reason = 'authorization_timeout'
                        request.state.local_mcp_diagnostic_exception = 'TimeoutError'
                        return JSONResponse({'detail': {'code': 'MCP_AUTHORIZATION_TIMEOUT',
                                                       'requestId': request.state.local_mcp_request_id}},
                                            status_code=504, headers=SECURITY_HEADERS)
                else:
                    denied = await authenticate(request, token)
                if denied is not None:
                    return denied
            elif (
                path in {MCP_PATH, AUTOMATION_PATH}
                and request.method != "OPTIONS"
                and not token
                and not request.cookies.get("access_token")
            ):
                return challenge(request)
            request.state.local_mcp_diagnostic_phase = 'dispatch'
            response = await call_next(request)
            if path in {MCP_PATH, AUTOMATION_PATH} and response.status_code == 401:
                return challenge(request, diagnostic_reason="downstream_unauthorized")
            if oauth_path:
                for key, value in SECURITY_HEADERS.items():
                    response.headers.setdefault(key, value)
                # Legacy CORS intentionally reflects origins for existing UI.
                # It must not expose cookie-authenticated consent or grants.
                browser_path = path.endswith("/authorize") or "/grants" in path
                if browser_path and request.headers.get("origin") != origin(request):
                    for key in list(response.headers):
                        if key.lower().startswith("access-control-"):
                            del response.headers[key]
            return response
        except SessionUnavailable:
            request.state.local_mcp_diagnostic_reason = "authorization_unavailable"
            return fail("authorization_unavailable", status=503)
        except RefreshInvalid:
            request.state.local_mcp_diagnostic_reason = "login_required"
            return fail("login_required", status=401)
        except HTTPException as exc:
            if isinstance(exc.detail, dict):
                code = exc.detail.get("code")
                if isinstance(code, str) and code in _MCP_DIAGNOSTIC_REASONS:
                    request.state.local_mcp_diagnostic_reason = code
            return JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers=exc.headers or SECURITY_HEADERS,
            )


# Same handlers and policy for reverse proxies stripping /api. The browser
# cookie and advertised endpoints remain /api/auth; no cookie scope widening.
for _route in list(router.routes):
    if _route.path.startswith("/api/"):
        router.add_api_route(
            _route.path[4:], _route.endpoint, methods=list(_route.methods), include_in_schema=False
        )
