"""Isolated OAuth fixtures only. No network, account switch or order execution."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from ati_shared_sdk.common.http_security import verify_token
from ati_shared_sdk.common.oauth_security import pkce_s256
from ati_shared_sdk.common.options.oauth_scopes import DEFAULT_SCOPES, SCOPES, TOOL_SCOPES
from src.server.browser_sessions import (
    COOKIE_NAME,
    get_session_store,
    RefreshInvalid,
    SessionUnavailable,
)
from src.server.config import AppSettings
from src.server.local_mcp_oauth import (
    router,
    LocalMCPAuthMiddleware,
    MCP_PATH,
    OAUTH_PATH,
    PRM_PATH,
)
from src.server.local_mcp_store import LocalMCPStore
from src.server.middleware import AuthMiddleware, CredentialedWildcardCORSMiddleware
from src.server.routes import auth, options
from tests.license_redis import make_license_manager

ORIGIN = "https://trading.example.test"
REDIRECT = "https://client.example.test/callback?keep=%2f+%20&bare"
VERIFIER = "v" * 64


@pytest.fixture
def app(tmp_path, monkeypatch):
    from ati_shared_sdk.common import user_preferences

    monkeypatch.setenv("USER_PREFERENCES_PATH", str(tmp_path / "preferences.json"))
    monkeypatch.setattr(user_preferences, "_REPOSITORY", None)
    app = FastAPI(lifespan=options.options_proxy_lifespan)
    app.state.settings = AppSettings(
        admin_username="fixture-admin",
        admin_password="fixture-password",
        jwt_secret="isolated-test-key",
        browser_session_db_path=str(tmp_path / "sessions.db"),
        options_mcp_public_origin=ORIGIN,
        browser_auth_allowed_origins=(ORIGIN,),
    )
    manager = make_license_manager("oauth-fixture")
    state = manager.load_state()
    expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    state.update(
        environment_id="fixture-env",
        license_state="active",
        activation_required=False,
        runtime_lease=dict(
            cloud_lease_id="fixture-lease",
            user_id="fixture-owner",
            tenant_id="fixture-tenant",
            entitlements={"local_trading.enabled": True, "local_trading.monitoring.enabled": True},
            expires_at=expiry,
            offline_hard_deadline_at=expiry,
        ),
        cloud_authorization=dict(
            enabled=True,
            environment_id="fixture-env",
            runtime_lease_id="fixture-lease",
            runtime_access_token="fixture-cloud-credential",
            runtime_access_token_expires_at=expiry,
        ),
    )
    state["eula"]["records"] = [
        dict(username="fixture-admin", version=state["eula"]["current_version"])
    ]
    manager.save_state(state)
    app.state.license_manager = manager
    app.state.auth_optional = False
    app.state.seen = []
    app.state.options_service_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://fixture-options"))
    )

    def downstream(request):
        app.state.seen.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"fixture": True}})

    app.state.options_service_transport = httpx.MockTransport(downstream)
    app.add_middleware(
        AuthMiddleware, secret=app.state.settings.jwt_secret, exempt_paths=("/api/login", "/login")
    )
    app.add_middleware(CredentialedWildcardCORSMiddleware, allow_methods=["*"], allow_headers=["*"])
    app.add_middleware(LocalMCPAuthMiddleware)
    for r in (
        router,
        auth.public_router,
        auth.router,
        auth.compat_public_router,
        auth.compat_router,
        options.router,
    ):
        app.include_router(r)
    return app


@pytest.fixture
def client(app):
    with TestClient(app, base_url=ORIGIN) as value:
        yield value


def registered(client, redirect=REDIRECT):
    r = client.post(
        OAUTH_PATH + "/register",
        json={"client_name": "<script>bad</script>", "redirect_uris": [redirect]},
    )
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def login(client):
    r = client.post(
        "/api/login",
        json={"username": "fixture-admin", "password": "fixture-password"},
        headers={"Origin": ORIGIN, "X-ATI-Client": "browser"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def consent(client, cid, scopes=DEFAULT_SCOPES):
    r = client.get(
        OAUTH_PATH + "/authorize",
        params=dict(
            client_id=cid,
            redirect_uri=REDIRECT,
            response_type="code",
            scope=" ".join(scopes),
            resource=ORIGIN + MCP_PATH,
            code_challenge=pkce_s256(VERIFIER),
            code_challenge_method="S256",
            state="fixture-state",
        ),
    )
    assert r.status_code == 200, r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "<script>bad</script>" not in r.text
    return re.search('name="csrf" value="([^"]+)"', r.text).group(1)


def grant(client, scopes=DEFAULT_SCOPES):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, scopes)
    r = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve"},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(REDIRECT + "&code=")
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["iss"] == [ORIGIN] and query["state"] == ["fixture-state"]
    values = dict(
        grant_type="authorization_code",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        code=query["code"][0],
        redirect_uri=REDIRECT,
        code_verifier=VERIFIER,
    )
    return cid, values


def access(client, scopes=DEFAULT_SCOPES):
    cid, values = grant(client, scopes)
    r = client.post(OAUTH_PATH + "/token", data=values)
    assert r.status_code == 200, r.text
    return cid, r.json()


def rpc(client, token, name="local_options_context", **extra):
    return client.post(
        MCP_PATH,
        headers={"Authorization": "Bearer " + token, **extra},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {}},
        },
    )


def test_discovery_and_trusted_canonical_origin(client, app):
    r = client.post(MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r.status_code == 401 and ORIGIN + PRM_PATH in r.headers["www-authenticate"]
    assert "account-admin" not in r.headers["www-authenticate"]
    for path in (PRM_PATH, "/.well-known/oauth-protected-resource"):
        r = client.get(
            path, headers={"Host": "attacker.invalid", "X-Forwarded-Host": "attacker.invalid"}
        )
        assert r.json()["resource"] == ORIGIN + MCP_PATH
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == ORIGIN and meta["code_challenge_methods_supported"] == ["S256"]
    app.state.settings = replace(app.state.settings, options_mcp_public_origin="")
    assert client.get(PRM_PATH).status_code == 503


def test_happy_path_exchange_and_legacy_compatibility(client, app):
    cid, tokens = access(client)
    r = rpc(client, tokens["access_token"], **{"X-ATI-Local-Cloud-User-Id": "attacker"})
    assert r.status_code == 200, r.text
    sent = app.state.seen[-1]
    assert tokens["access_token"] not in str(sent.headers)
    claims = verify_token(sent.headers["authorization"].split()[1], app.state.settings.jwt_secret)
    assert claims["sub"] == "fixture-admin" and claims["exp"] - claims["iat"] <= 60
    assert sent.headers["x-ati-local-cloud-user-id"] == "fixture-owner"
    assert sent.headers["x-ati-cloud-authorization"] == "Bearer fixture-cloud-credential"
    assert client.get("/api/auth/mcp/grants").json()["items"][0]["client_id"] == cid
    assert (
        client.get(
            "/api/auth/me", headers={"Authorization": "Bearer " + tokens["access_token"]}
        ).status_code
        == 401
    )
    legacy = client.post(
        "/api/login", json={"username": "fixture-admin", "password": "fixture-password"}
    ).json()["access_token"]
    assert rpc(client, legacy).status_code == 200
    assert app.state.seen[-1].headers["authorization"] == "Bearer " + legacy


@pytest.mark.parametrize("name,required", list(TOOL_SCOPES.items()))
def test_every_tool_scope_gate_no_downstream_on_denial(client, app, name, required):
    _, tokens = access(client, ("local-options:connect",))
    assert rpc(client, tokens["access_token"], name).status_code == 403
    assert app.state.seen == []
    _, tokens = access(client, ("local-options:connect", *sorted(required)))
    assert rpc(client, tokens["access_token"], name).status_code == 200
    assert len(app.state.seen) == 1


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"jsonrpc": "2.0", "method": []},
        {"jsonrpc": "2.0", "method": {}},
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "local_options_start"}},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "unknown"}},
    ],
)
def test_unknown_batch_notification_fail_closed(client, app, payload):
    _, tokens = access(client, SCOPES)
    assert (
        client.post(
            MCP_PATH, json=payload, headers={"Authorization": "Bearer " + tokens["access_token"]}
        ).status_code
        == 403
    )
    assert not app.state.seen


def test_consent_csrf_deny_single_use_and_cookie_rotation(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid)
    for origin in ("https://evil.test", "null", ""):
        assert (
            client.post(
                OAUTH_PATH + "/authorize",
                data={"csrf": nonce, "decision": "approve"},
                headers={"Origin": origin},
            ).status_code
            == 403
        )
    assert (
        client.post(
            OAUTH_PATH + "/authorize",
            data={"csrf": nonce, "decision": "deny"},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            OAUTH_PATH + "/authorize",
            data={"csrf": nonce, "decision": "approve"},
            headers={"Origin": ORIGIN},
        ).status_code
        == 400
    )
    nonce = consent(client, cid)
    cookie = client.cookies.get(COOKIE_NAME)
    sessions = get_session_store(app)
    sessions.refresh(cookie, app.state.settings)
    with pytest.raises(RefreshInvalid):
        sessions.authenticate_cookie(cookie, app.state.settings)
    assert (
        client.post(
            OAUTH_PATH + "/authorize",
            data={"csrf": nonce, "decision": "approve"},
            headers={"Origin": ORIGIN},
        ).status_code
        == 401
    )
    assert not app.state.local_mcp_store.grants("fixture-admin")


def test_code_binding_and_atomic_redemption(client, app):
    _, values = grant(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.post(OAUTH_PATH + "/token", data=values), range(2))
        )
    assert sorted(r.status_code for r in responses) == [200, 400]
    assert sum(len(app.state.local_mcp_store.grants("fixture-admin")) for _ in [0]) == 1
    for field, value in [
        ("code_verifier", "x" * 42),
        ("redirect_uri", REDIRECT + "/wrong"),
        ("resource", ORIGIN + "/wrong"),
    ]:
        _, data = grant(client)
        data[field] = value
        assert client.post(OAUTH_PATH + "/token", data=data).status_code == 400


def test_refresh_replay_revokes_family_and_foreign_binding_does_not(client, app):
    cid, tokens = access(client)
    body = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
    )
    bad = {**body, "client_id": "foreign"}
    assert client.post(OAUTH_PATH + "/token", data=bad).status_code == 400
    assert rpc(client, tokens["access_token"]).status_code == 200
    child = client.post(OAUTH_PATH + "/token", data=body).json()
    assert client.post(OAUTH_PATH + "/token", data=body).status_code == 400
    assert rpc(client, child["access_token"]).status_code == 401
    assert rpc(client, tokens["access_token"]).status_code == 401


def test_refresh_concurrency_revocation_and_restart(client, app):
    cid, tokens = access(client)
    body = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        rs = list(pool.map(lambda _: client.post(OAUTH_PATH + "/token", data=body), range(2)))
    assert sorted(r.status_code for r in rs) == [200, 400]
    winner = next(r.json() for r in rs if r.status_code == 200)
    app.state.local_mcp_store = LocalMCPStore(get_session_store(app))
    assert rpc(client, winner["access_token"]).status_code == 401
    cid, tokens = access(client)
    assert (
        client.post(
            OAUTH_PATH + "/revoke", data={"token": tokens["refresh_token"], "client_id": cid}
        ).status_code
        == 200
    )
    assert rpc(client, tokens["access_token"]).status_code == 401


@pytest.mark.parametrize(
    "change", ["owner", "tenant", "environment", "entitlement", "password", "eula"]
)
def test_native_identity_policy_changes_reject(client, app, change):
    _, tokens = access(client)
    manager = app.state.license_manager
    state = manager.load_state()
    if change == "owner":
        state["runtime_lease"]["user_id"] = "other"
    if change == "tenant":
        state["runtime_lease"]["tenant_id"] = "other"
    if change == "environment":
        state["environment_id"] = "other"
    if change == "entitlement":
        state["runtime_lease"]["entitlements"]["local_trading.monitoring.enabled"] = False
    if change == "eula":
        state["eula"]["records"] = []
    if change == "password":
        app.state.settings = replace(app.state.settings, admin_password="changed")
    manager.save_state(state)
    assert rpc(client, tokens["access_token"]).status_code in (401, 403)
    assert not app.state.seen


@pytest.mark.parametrize("change", ["owner", "password"])
def test_observed_identity_change_permanently_revokes(client, app, change):
    cid, tokens = access(client)
    manager = app.state.license_manager
    original = deepcopy(manager.load_state())
    settings = app.state.settings
    if change == "owner":
        state = manager.load_state()
        state["runtime_lease"]["user_id"] = "changed-owner"
        manager.save_state(state)
    else:
        app.state.settings = replace(settings, admin_password="changed-password")
    assert rpc(client, tokens["access_token"]).status_code == 401
    manager.save_state(original)
    assert manager.load_state()["runtime_lease"]["user_id"] == "fixture-owner"
    app.state.settings = settings
    assert rpc(client, tokens["access_token"]).status_code == 401
    assert (
        client.post(
            OAUTH_PATH + "/token",
            data=dict(
                grant_type="refresh_token",
                client_id=cid,
                resource=ORIGIN + MCP_PATH,
                refresh_token=tokens["refresh_token"],
            ),
        ).status_code
        == 400
    )


def test_forwarding_uses_same_captured_revision(client, app, monkeypatch):
    _, tokens = access(client)
    manager = app.state.license_manager
    original = manager.delegated_authorization_context

    def capture_then_change():
        capture = original()
        state = manager.load_state()
        state["runtime_lease"]["user_id"] = "new-owner"
        state["cloud_authorization"]["runtime_access_token"] = "new-owner-token"
        manager.save_state(state)
        return capture

    monkeypatch.setattr(
        type(manager), "delegated_authorization_context", lambda self: capture_then_change()
    )
    assert rpc(client, tokens["access_token"]).status_code == 200
    sent = app.state.seen[-1]
    assert sent.headers["x-ati-local-cloud-user-id"] == "fixture-owner"
    assert sent.headers["x-ati-cloud-authorization"] == "Bearer fixture-cloud-credential"
    assert rpc(client, tokens["access_token"]).status_code == 401


def test_storage_failure_and_no_plaintext_credentials(client, app):
    _, tokens = access(client)
    path = get_session_store(app).path
    contents = path.read_bytes()
    for secret in (*tokens.values(), VERIFIER, client.cookies.get(COOKIE_NAME)):
        if isinstance(secret, str) and len(secret) > 20:
            assert secret.encode() not in contents
    assert path.stat().st_mode & 0o077 == 0
    with get_session_store(app)._transaction() as db:
        db.execute("UPDATE local_mcp_oauth SET payload='{}'")
    assert rpc(client, tokens["access_token"]).status_code == 503


def test_access_expiry_does_not_destroy_refresh_and_absolute_deadline(client, app):
    cid, tokens = access(client)
    store = app.state.local_mcp_store

    def expire_access(state, db):
        state["tokens"][0]["expires"] = 0

    store.transaction(expire_access)
    assert rpc(client, tokens["access_token"]).status_code == 401
    body = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
    )
    r = client.post(OAUTH_PATH + "/token", data=body)
    assert r.status_code == 200
    saved = store.transaction(lambda state, db: state["tokens"], write=False)
    assert saved[0]["familyExpires"] == saved[1]["familyExpires"]
    assert saved[1]["refreshExpires"] <= saved[1]["familyExpires"]

    def expire_family(state, db):
        state["tokens"][-1]["refreshExpires"] = 0

    store.transaction(expire_family)
    assert (
        client.post(
            OAUTH_PATH + "/token", data={**body, "refresh_token": r.json()["refresh_token"]}
        ).status_code
        == 400
    )
    assert rpc(client, r.json()["access_token"]).status_code == 401


def test_policy_denial_issues_no_hidden_credentials(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, SCOPES)
    manager = app.state.license_manager
    state = manager.load_state()
    state["eula"]["records"] = []
    manager.save_state(state)
    r = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve"},
        headers={"Origin": ORIGIN},
    )
    assert r.status_code == 403
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not saved["codes"] and not saved["tokens"]
    state["eula"]["records"] = [
        dict(username="fixture-admin", version=state["eula"]["current_version"])
    ]
    manager.save_state(state)
    _, values = grant(client)
    state["eula"]["records"] = []
    manager.save_state(state)
    assert client.post(OAUTH_PATH + "/token", data=values).status_code == 403
    assert not app.state.local_mcp_store.transaction(lambda state, db: state["tokens"], write=False)


def test_wrong_token_kinds_issuer_resource_and_grant_revoke(client, app):
    _, tokens = access(client)
    for value in (
        tokens["refresh_token"],
        "lmcp_code_fixture",
        "mcp_studio_fixture",
        "lmcp_missing",
    ):
        assert rpc(client, value).status_code == 401
    assert not app.state.seen
    family = client.get("/api/auth/mcp/grants").json()["items"][0]["id"]
    assert (
        client.post(
            "/api/auth/mcp/grants/" + family + "/revoke", headers={"Origin": ORIGIN}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/auth/mcp/grants/" + family + "/revoke",
            headers={"Origin": ORIGIN, "X-ATI-CSRF": "1"},
        ).status_code
        == 204
    )
    assert rpc(client, tokens["access_token"]).status_code == 401
    for key in ("issuer", "resource", "scopes"):
        _, tokens = access(client)

        def change(state, db):
            state["tokens"][-1][key] = [] if key == "scopes" else "https://foreign.invalid"

        app.state.local_mcp_store.transaction(change)
        assert rpc(client, tokens["access_token"]).status_code == 401


def test_strict_forms_redirects_cors_and_noncanonical_login(client, app):
    assert (
        client.post(
            OAUTH_PATH + "/token",
            content="client_id=a&client_id=b",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 400
    )
    for uri in (
        "https://user:pass@client.test/cb",
        "https://client.test/#fragment",
        "https://client.test/cb?state=x",
        "https://client.test/回调",
        "http://remote.test/cb",
    ):
        assert (
            client.post(OAUTH_PATH + "/register", json={"redirect_uris": [uri]}).status_code == 400
        )
    registered(client)
    login(client)
    r = client.get(OAUTH_PATH + "/authorize", headers={"Host": "evil.test"})
    assert r.status_code == 403 and "Sign in" not in r.text
    r = client.get("/api/auth/mcp/grants", headers={"Origin": "https://evil.test"})
    assert "access-control-allow-origin" not in r.headers


def test_bundled_access_logger_does_not_record_oauth_urls():
    import logging
    from src.server.local_mcp_oauth import OAuthAccessLogFilter

    guard = OAuthAccessLogFilter()
    for path in (
        "/api/auth/mcp/oauth/authorize?state=fixture-sensitive",
        "/auth/mcp/oauth/token?code=fixture-code",
    ):
        record = logging.LogRecord(
            "uvicorn.access",
            20,
            "fixture",
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("client", "GET", path, "1.1", 200),
            None,
        )
        assert not guard.filter(record)
    record = logging.LogRecord(
        "uvicorn.access",
        20,
        "fixture",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("client", "GET", "/healthz", "1.1", 200),
        None,
    )
    assert guard.filter(record)


def test_native_read_failure_is_retryable_without_revoking_grant(client, app, monkeypatch):
    _, tokens = access(client)
    manager = app.state.license_manager
    original = type(manager).delegated_authorization_context

    def unavailable(self):
        raise RuntimeError("fixture storage outage")

    monkeypatch.setattr(type(manager), "delegated_authorization_context", unavailable)
    r = rpc(client, tokens["access_token"])
    assert r.status_code == 503 and r.json()["error"] == "authorization_unavailable"
    assert not app.state.seen
    monkeypatch.setattr(type(manager), "delegated_authorization_context", original)
    assert rpc(client, tokens["access_token"]).status_code == 200


def authorization_params(cid, **overrides):
    values = dict(
        client_id=cid,
        redirect_uri=REDIRECT,
        response_type="code",
        scope=" ".join(DEFAULT_SCOPES),
        resource=ORIGIN + MCP_PATH,
        code_challenge=pkce_s256(VERIFIER),
        code_challenge_method="S256",
        state="fixture-private-state",
    )
    values.update(overrides)
    return values


@pytest.mark.parametrize(
    "extension",
    [
        "prompt",
        "access_type",
        "audience",
        "response_mode",
        "client_metadata",
        "issuer",
        "scopes",
        "request_uri",
    ],
)
def test_authorization_ignores_unknown_extensions_before_consent(client, app, extension):
    cid = registered(client)
    login(client)
    values = authorization_params(cid, **{extension: "fixture-ignored-extension"})
    response = client.get(OAUTH_PATH + "/authorize", params=values)
    assert response.status_code == 200, response.text
    assert "fixture-ignored-extension" not in response.text
    raw = app.state.local_mcp_store.transaction(lambda state, db: json.dumps(state), write=False)
    assert "fixture-ignored-extension" not in raw
    assert not app.state.local_mcp_store.grants("fixture-admin")
    assert not app.state.seen


@pytest.mark.parametrize("signed_in", [False, True])
@pytest.mark.parametrize(
    "extra_headers",
    [{}, {"Origin": "https://external-client.test", "Sec-Fetch-Site": "cross-site"}],
)
def test_authorization_get_supports_external_navigation_without_post_csrf(
    client, extra_headers, signed_in
):
    cid = registered(client)
    if signed_in:
        login(client)
    response = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid), headers=extra_headers
    )
    assert response.status_code == 200
    assert (
        "Authorize Local Options MCP" if signed_in else "Sign in to ATI Trading"
    ) in response.text
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_empty_optional_authorization_values_are_omitted(client):
    cid = registered(client)
    login(client)
    response = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, scope="", state="")
    )
    assert response.status_code == 200
    assert "local-options:connect" in response.text and "local-options:read" in response.text
    assert "local-options:trade" not in response.text


@pytest.mark.parametrize(
    "field",
    [
        "client_id",
        "redirect_uri",
        "resource",
        "response_type",
        "code_challenge",
        "code_challenge_method",
        "scope",
        "state",
        "prompt",
    ],
)
def test_authorization_still_rejects_duplicate_even_blank_or_unknown(client, field):
    cid = registered(client)
    values = list(authorization_params(cid).items())
    if field == "prompt":
        values.append((field, "first"))
    values.append((field, ""))
    response = client.get(OAUTH_PATH + "/authorize", params=values)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize(
    "overrides,description",
    [
        (
            {"client_id": "unknown-private-client"},
            "Client registration or redirect_uri is invalid.",
        ),
        (
            {"redirect_uri": "https://unregistered.example.test/callback"},
            "Client registration or redirect_uri is invalid.",
        ),
        (
            {"resource": "https://wrong.example.test/mcp"},
            "resource must match the canonical MCP resource.",
        ),
        ({"resource": ""}, "resource must match the canonical MCP resource."),
        (
            {"scope": "local-options:trade"},
            "Requested scope is unsupported or missing local-options:connect.",
        ),
        (
            {"scope": "local-options:connect unknown"},
            "Requested scope is unsupported or missing local-options:connect.",
        ),
        ({"response_type": "token"}, "Only response_type=code is supported."),
        ({"code_challenge_method": "plain"}, "A valid PKCE S256 code_challenge is required."),
        (
            {"code_challenge": "bad-private-challenge"},
            "A valid PKCE S256 code_challenge is required.",
        ),
    ],
)
def test_authorization_safe_diagnostics_preserve_core_validation(
    client, app, overrides, description
):
    cid = registered(client)
    values = authorization_params(cid, **overrides, prompt="consent")
    response = client.get(OAUTH_PATH + "/authorize", params=values)
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request", "error_description": description}
    assert "fixture-private-state" not in response.text
    assert "unknown-private-client" not in response.text
    assert "bad-private-challenge" not in response.text
    assert "no-store" in response.headers["cache-control"]
    assert not app.state.local_mcp_store.grants("fixture-admin")
    assert not app.state.seen


def test_authorization_diagnostics_distinguish_proxy_host_without_trusting_forwarded(client):
    cid = registered(client)
    response = client.get(
        OAUTH_PATH + "/authorize",
        params=authorization_params(cid),
        headers={"Host": "internal-proxy", "X-Forwarded-Host": "trading.example.test"},
    )
    assert response.status_code == 403
    assert response.json() == {
        "error": "invalid_request",
        "error_description": "Authorization request Host must match the configured issuer.",
    }


@pytest.mark.parametrize("extension", ["x" * 4097, "x" * 17000])
def test_authorization_ignored_extension_size_limits_remain(client, extension):
    cid = registered(client)
    response = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, prompt=extension)
    )
    assert response.status_code == 400
    assert (
        response.json()["error_description"]
        == "Authorization parameters are malformed, repeated or too large."
    )
    assert extension not in response.text


def test_authorization_decoded_duplicate_still_rejected(client):
    from urllib.parse import urlencode

    cid = registered(client)
    query = urlencode(authorization_params(cid)) + "&%73cope="
    response = client.get(OAUTH_PATH + "/authorize?" + query)
    assert response.status_code == 400
    assert (
        response.json()["error_description"]
        == "Authorization parameters are malformed, repeated or too large."
    )


def test_reported_chatgpt_ui_locales_authorization_request(client, app):
    """Public callback/protocol shape only; all identifiers/PKCE are local fixtures."""
    callback = "https://chatgpt.com/connector_platform_oauth_redirect"
    cid = registered(client, redirect=callback)
    values = dict(
        response_type="code",
        client_id=cid,
        redirect_uri=callback,
        scope="local-options:connect local-options:read",
        code_challenge=pkce_s256(VERIFIER),
        code_challenge_method="S256",
        resource=ORIGIN + MCP_PATH,
        state="oauth_s_isolated_fixture",
        ui_locales="zh-CN",
    )
    response = client.get(OAUTH_PATH + "/authorize", params=values)
    assert response.status_code == 200
    assert "Sign in to ATI Trading" in response.text
    login(client)
    response = client.get(OAUTH_PATH + "/authorize", params=values)
    assert response.status_code == 200
    assert "Authorize Local Options MCP" in response.text
    assert callback in response.text
    assert "local-options:trade" not in response.text
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert len(state["consents"]) == 1
    saved = state["consents"][0]["values"]
    assert "ui_locales" not in saved
    assert saved["scopes"] == list(DEFAULT_SCOPES)
    assert saved["resource"] == ORIGIN + MCP_PATH
    assert saved["redirect_uri"] == callback
    assert not state["codes"] and not state["tokens"] and not app.state.seen
