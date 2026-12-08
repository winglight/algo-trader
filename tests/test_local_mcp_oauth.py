"""Isolated OAuth fixtures only. No network, account switch or order execution."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from html.parser import HTMLParser
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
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
from src.server.config import AppSettings, browser_cors_origins
from src.server.local_mcp_oauth import (
    router,
    LocalMCPAuthMiddleware,
    MCP_PATH,
    OAUTH_PATH,
    PRM_PATH,
)
from src.server.local_mcp_store import LocalMCPStore
from src.server.middleware import AuthMiddleware
from src.server.routes import auth, options
from tests.license_redis import make_license_manager

ORIGIN = "https://trading.example.test"
REDIRECT = "https://client.example.test/callback?keep=%2f+%20&bare"
VERIFIER = "v" * 64
RETIRED_OPTIONS_OPERATIONS = {
    "local_options_confirm_plan", "local_options_daily_first", "local_options_prepare_plan",
    "local_options_review_plan", "local_options_start", "local_options_stop_entries",
}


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
    from tests.product_fixture import authorize_products
    authorize_products(manager,monkeypatch,state=state)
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
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(browser_cors_origins(app.state.settings)),
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=app.state.settings.cors_allow_credentials,
    )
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


def selection(scopes):
    return {"scope_" + scope: "1" for scope in scopes}


def grant(client, scopes=DEFAULT_SCOPES, *, duration=None):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, scopes)
    decision = {"csrf": nonce, "decision": "approve", **selection(scopes)}
    if duration is not None:
        decision["grant_duration"] = duration
    r = client.post(
        OAUTH_PATH + "/authorize",
        data=decision,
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
    assert all(scope in r.headers["www-authenticate"] for scope in SCOPES)
    for path in (PRM_PATH, "/.well-known/oauth-protected-resource"):
        r = client.get(
            path, headers={"Host": "attacker.invalid", "X-Forwarded-Host": "attacker.invalid"}
        )
        assert r.json()["resource"] == ORIGIN + MCP_PATH
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == ORIGIN and meta["code_challenge_methods_supported"] == ["S256"]
    app.state.settings = replace(app.state.settings, options_mcp_public_origin="")
    assert client.get(PRM_PATH).json()['resource'] == ORIGIN + MCP_PATH


@pytest.mark.parametrize('local',['http://127.0.0.1:5173','http://localhost:5173','http://[::1]:5173'])
def test_local_origin_discovery_needs_no_separate_config(app,local):
    app.state.settings=replace(app.state.settings,options_mcp_public_origin='',browser_auth_allowed_origins=())
    # This Starlette version splits an IPv6 base_url incorrectly; the Host
    # header still exercises the exact ASGI IPv6 URL seen by the application.
    with TestClient(app,base_url='http://127.0.0.1:5173',headers={'Host':urlsplit(local).netloc}) as browser:
        resource=browser.get('/.well-known/oauth-protected-resource/automation/mcp')
        assert resource.status_code==200
        assert resource.json()['resource']==local+'/automation/mcp'
        assert browser.get('/.well-known/oauth-authorization-server').json()['issuer']==local
        rejected=browser.get(PRM_PATH,headers={'Host':'attacker.invalid','X-Forwarded-Host':'127.0.0.1:5173'})
        assert rejected.status_code==503


def test_invalid_explicit_origin_does_not_fall_back_to_request(app):
    app.state.settings=replace(app.state.settings,options_mcp_public_origin='https://invalid.example/path')
    with TestClient(app,base_url='http://127.0.0.1:5173') as browser:
        assert browser.get(PRM_PATH).status_code==503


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
    response = rpc(client, tokens["access_token"], name)
    if name in RETIRED_OPTIONS_OPERATIONS:
        assert response.status_code == 403
        assert app.state.seen == []
    else:
        assert response.status_code == 200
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
                data={"csrf": nonce, "decision": "approve", **selection(DEFAULT_SCOPES)},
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
            data={"csrf": nonce, "decision": "approve", **selection(DEFAULT_SCOPES)},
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
            data={"csrf": nonce, "decision": "approve", **selection(DEFAULT_SCOPES)},
            headers={"Origin": ORIGIN},
        ).status_code
        == 401
    )
    assert not app.state.local_mcp_store.grants("fixture-admin")


def test_public_https_consent_referrer_policy_and_csrf_boundaries(app):
    """HTTP regression, not a browser run: retain Origin without query referrers.

    Fetch section 3.2 serializes native form POST Origin as null under
    no-referrer. Only HTML may override it; code redirects remain no-referrer.
    TestClient never contacts the public host or callback below.
    """
    public = "https://ati-trading.broyustudio.com"
    callback = "https://chatgpt.com/connector_platform_oauth_redirect"
    app.state.settings = replace(
        app.state.settings,
        options_mcp_public_origin=public,
        browser_auth_allowed_origins=(public,),
    )
    with TestClient(app, base_url=public) as browser:
        cid = registered(browser, callback)
        params = dict(
            client_id=cid,
            redirect_uri=callback,
            response_type="code",
            resource=public + MCP_PATH,
            code_challenge=pkce_s256(VERIFIER),
            code_challenge_method="S256",
            state="fake-csrf-regression-state",
            ui_locales="zh-CN",
        )
        signed_out = browser.get(OAUTH_PATH + "/authorize", params=params)
        assert signed_out.status_code == 200
        assert "Sign in to ATI Trading" in signed_out.text
        assert signed_out.headers["referrer-policy"] == "strict-origin"
        assert signed_out.headers["content-security-policy"].endswith("form-action 'self'")
        response = browser.post(
            "/api/login",
            json={"username": "fixture-admin", "password": "fixture-password"},
            headers={"Origin": public, "X-ATI-Client": "browser"},
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "Path=/api/auth" in cookie and "HttpOnly" in cookie
        assert "Secure" in cookie and "SameSite=lax" in cookie
        shown = browser.get(OAUTH_PATH + "/authorize", params=params)
        assert shown.status_code == 200
        assert shown.headers["referrer-policy"] == "strict-origin"
        assert "form-action 'self'" in shown.headers["content-security-policy"]
        assert shown.headers["content-security-policy"].endswith(
            "form-action 'self' https://chatgpt.com"
        )
        assert "connector_platform_oauth_redirect" not in shown.headers["content-security-policy"]
        assert params["state"] not in shown.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in shown.headers["content-security-policy"]
        assert shown.headers["cache-control"] == "no-store"
        for scope in SCOPES:
            assert scope in shown.text
        nonce = re.search('name="csrf" value="([^"]+)"', shown.text).group(1)
        before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
        for headers in (
            {},
            {"Origin": "null"},
            {"Origin": "https://foreign.example.test"},
            {"Origin": public, "Sec-Fetch-Site": "cross-site"},
        ):
            rejected = browser.post(
                OAUTH_PATH + "/authorize",
                data={"csrf": nonce, "decision": "approve", **selection(SCOPES)},
                headers=headers,
                follow_redirects=False,
            )
            assert rejected.status_code == 403
            assert rejected.json() == {"detail": {"code": "csrf_rejected"}}
            assert rejected.headers["referrer-policy"] == "no-referrer"
            assert (
                app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
                == before
            )
        rejected = browser.post(
            OAUTH_PATH + "/authorize",
            data={"csrf": "fake-wrong-nonce", "decision": "approve"},
            headers={"Origin": public},
        )
        assert rejected.status_code == 400
        assert rejected.headers["referrer-policy"] == "no-referrer"
        assert app.state.local_mcp_store.transaction(lambda state, db: state, write=False) == before
        approved = browser.post(
            OAUTH_PATH + "/authorize",
            data={"csrf": nonce, "decision": "approve", **selection(SCOPES)},
            headers={"Origin": public, "Sec-Fetch-Site": "same-origin"},
            follow_redirects=False,
        )
        assert approved.status_code == 303
        assert approved.headers["referrer-policy"] == "no-referrer"
        query = parse_qs(urlsplit(approved.headers["location"]).query)
        assert query["state"] == [params["state"]] and query["iss"] == [public]
        exchanged = browser.post(
            OAUTH_PATH + "/token",
            data=dict(
                grant_type="authorization_code",
                client_id=cid,
                resource=public + MCP_PATH,
                redirect_uri=callback,
                code=query["code"][0],
                code_verifier=VERIFIER,
            ),
        )
        assert exchanged.status_code == 200
        assert exchanged.headers["referrer-policy"] == "no-referrer"
        assert set(exchanged.json()["scope"].split()) == set(SCOPES)
        assert not app.state.seen


@pytest.mark.parametrize(
    "callback,expected",
    [
        ("https://chatgpt.com/connector_platform_oauth_redirect", "https://chatgpt.com"),
        ("https://client.example.test:8443/callback?query=fixture", "https://client.example.test:8443"),
        ("https://client.example.test/cb;script-src?x='unsafe-inline'", "https://client.example.test"),
        ("http://localhost:9001/callback", "http://localhost:9001"),
        ("http://127.0.0.1:9001/callback", "http://127.0.0.1:9001"),
        ("http://[::1]:9001/callback", "http://[::1]:9001"),
    ],
)
def test_consent_csp_callback_source_has_only_safe_origin(callback, expected):
    from src.server.local_mcp_oauth import callback_form_source

    assert callback_form_source(callback) == expected


@pytest.mark.parametrize(
    "callback",
    [
        "https://*.example.test/callback",
        "https://client.example.test;script-src/callback",
        "https://client.example.test%3bscript-src/callback",
        "https://client.example.test'/callback",
        "https://client.example.test\"/callback",
        "https://client.example.test,/callback",
        "https://[::1%zone]:9001/callback",
    ],
)
def test_consent_rejects_unsafe_callback_csp_authority_before_nonce(client, app, callback):
    cid = registered(client, callback)
    login(client)
    response = client.get(
        OAUTH_PATH + "/authorize",
        params={**authorization_params(cid), "redirect_uri": callback},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"].endswith("form-action 'self'")
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not state["consents"] and not state["codes"] and not state["tokens"]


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
    first_grant = client.get("/api/auth/mcp/grants").json()["items"][0]
    assert first_grant["authorized_at"] > 0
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
    assert client.get("/api/auth/mcp/grants").json()["items"][0] == first_grant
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
    if change == "entitlement":
        assert rpc(client, tokens["access_token"]).status_code == 200
    else:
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
    for secret in (
        tokens["access_token"],
        tokens["refresh_token"],
        VERIFIER,
        client.cookies.get(COOKIE_NAME),
    ):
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


def test_selected_grant_duration_caps_refresh_and_is_unchanged_on_rotation(client, app):
    cid, values = grant(client, duration="3600")
    issued = client.post(OAUTH_PATH + "/token", data=values)
    assert issued.status_code == 200
    rotated = client.post(OAUTH_PATH + "/token", data=dict(
        grant_type="refresh_token", client_id=cid, resource=ORIGIN + MCP_PATH,
        refresh_token=issued.json()["refresh_token"],
    ))
    assert rotated.status_code == 200
    first, second = app.state.local_mcp_store.transaction(lambda state, db: state["tokens"], write=False)
    assert 3590 < first["familyExpires"] - first["issued"] <= 3600
    assert first["refreshExpires"] == second["refreshExpires"] == second["familyExpires"] == first["familyExpires"]


def test_unsupported_grant_duration_cannot_issue_a_code(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, DEFAULT_SCOPES)
    response = client.post(OAUTH_PATH + "/authorize", headers={"Origin": ORIGIN}, follow_redirects=False,
        data={"csrf": nonce, "decision": "approve", "grant_duration": "99999999", **selection(DEFAULT_SCOPES)})
    assert response.status_code == 400
    assert not app.state.local_mcp_store.transaction(lambda state, db: state["codes"], write=False)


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
        data={"csrf": nonce, "decision": "approve", **selection(DEFAULT_SCOPES)},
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
    assert all(scope in response.text for scope in SCOPES)
    assert "not granted until you authorize" in response.text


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
    assert '<select name="grant_duration"' in response.text
    assert '<option value="7776000" selected>90 days</option>' in response.text
    assert callback in response.text
    assert 'name="scope_local-options:trade" value="1">' in response.text
    assert "additional permission; only granted if selected" in response.text
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert len(state["consents"]) == 1
    saved = state["consents"][0]["values"]
    assert "ui_locales" not in saved
    assert saved["scopes"] == list(DEFAULT_SCOPES)
    assert saved["resource"] == ORIGIN + MCP_PATH
    assert saved["redirect_uri"] == callback
    assert not state["codes"] and not state["tokens"] and not app.state.seen


def token_exchange_fixture(client, grant_type):
    cid, values = grant(client)
    if grant_type == "refresh_token":
        first = client.post(OAUTH_PATH + "/token", data=values)
        assert first.status_code == 200
        values = dict(
            grant_type="refresh_token",
            client_id=cid,
            resource=ORIGIN + MCP_PATH,
            refresh_token=first.json()["refresh_token"],
        )
    return values


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_token_unknown_extensions_ignored_without_changing_binding(
    client, app, monkeypatch, grant_type
):
    values = token_exchange_fixture(client, grant_type)
    native_exchange = app.state.local_mcp_store.exchange
    captured = []

    def exchange(values, *args):
        captured.append(dict(values))
        return native_exchange(values, *args)

    monkeypatch.setattr(app.state.local_mcp_store, "exchange", exchange)
    extra = dict(
        issuer="fixture-ignored-marker",
        audience="fixture-ignored-marker",
        scopes="fixture-ignored-marker",
        ui_locales="zh-CN",
        request_uri="https://never-fetch.invalid/fixture-ignored-marker",
    )
    response = client.post(OAUTH_PATH + "/token", data={**values, **extra})
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == " ".join(DEFAULT_SCOPES)
    assert captured == [values]
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert "fixture-ignored-marker" not in json.dumps(state)
    for issued in state["tokens"]:
        assert issued["issuer"] == ORIGIN and issued["resource"] == ORIGIN + MCP_PATH
        assert issued["scopes"] == list(DEFAULT_SCOPES)
    assert not app.state.seen


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    "field,value,error",
    [
        ("client_secret", "fixture-no-public-secret", "invalid_request"),
        ("client_assertion", "fixture-no-assertion-auth", "invalid_request"),
        ("client_assertion_type", "fixture-no-assertion-auth", "invalid_request"),
        ("resource", "https://wrong.example.test/mcp", "invalid_target"),
        ("resource", "", "invalid_target"),
    ],
)
def test_token_recognized_fields_not_discarded_or_scope_expanded(
    client, app, grant_type, field, value, error
):
    values = token_exchange_fixture(client, grant_type)
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    response = client.post(
        OAUTH_PATH + "/token", data={**values, field: value, "audience": "ignored"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == error
    after = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert after == before
    assert client.post(OAUTH_PATH + "/token", data=values).status_code == 200
    assert not app.state.seen


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_token_empty_optional_scope_omitted_without_scope_change(client, grant_type):
    values = token_exchange_fixture(client, grant_type)
    response = client.post(OAUTH_PATH + "/token", data={**values, "scope": "", "ui_locales": ""})
    assert response.status_code == 200
    assert response.json()["scope"] == " ".join(DEFAULT_SCOPES)


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize("field", ["client_id", "resource", "scope", "audience"])
def test_token_duplicate_core_or_unknown_rejected_before_exchange(client, app, grant_type, field):
    from urllib.parse import urlencode

    values = token_exchange_fixture(client, grant_type)
    pairs = list(values.items())
    if field not in values:
        pairs.append((field, "first"))
    pairs.append((field, ""))
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    response = client.post(
        OAUTH_PATH + "/token",
        content=urlencode(pairs),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 400 and response.json()["error"] == "invalid_request"
    assert app.state.local_mcp_store.transaction(lambda state, db: state, write=False) == before


def test_registration_ignores_unrecognized_metadata_without_fetch_or_privilege(client, app):
    response = client.post(
        OAUTH_PATH + "/register",
        json={
            "client_name": "fixture",
            "redirect_uris": [REDIRECT],
            "logo_uri": "https://never-fetch.invalid/fixture-ignored-metadata",
            "jwks_uri": "http://169.254.169.254/fixture-ignored-metadata",
            "client_id": "fixture-ignored-metadata",
            "issuer": "fixture-ignored-metadata",
            "software_statement": "fixture-ignored-metadata",
            "vendor_extension": {"administrator": True, "scope": "local-options:trade"},
        },
    )
    assert response.status_code == 201, response.text
    metadata = response.json()
    assert metadata["client_id"].startswith("local_mcp_client_")
    assert metadata["token_endpoint_auth_method"] == "none"
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert "fixture-ignored-metadata" not in json.dumps(state)
    assert "vendor_extension" not in metadata and "jwks_uri" not in metadata
    assert (
        not state["consents"] and not state["codes"] and not state["tokens"] and not app.state.seen
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("redirect_uris", ["https://user:password@evil.test/callback"]),
        ("redirect_uris", ["https://client.test/callback#fragment"]),
        ("token_endpoint_auth_method", "client_secret_post"),
        ("grant_types", ["client_credentials"]),
        ("response_types", ["token"]),
    ],
)
def test_registration_ignored_extensions_do_not_override_known_metadata(client, field, value):
    response = client.post(
        OAUTH_PATH + "/register",
        json={
            "redirect_uris": [REDIRECT],
            "vendor_extension": "ignored",
            field: value,
        },
    )
    assert response.status_code == 400 and response.json()["error"] == "invalid_client_metadata"


@pytest.mark.parametrize(
    "field", ["redirect_uris", "token_endpoint_auth_method", "vendor_extension"]
)
def test_registration_duplicate_json_metadata_rejected(client, field):
    value = [REDIRECT] if field == "redirect_uris" else "none"
    content = '{"redirect_uris":' + json.dumps([REDIRECT])
    if field != "redirect_uris":
        content += "," + json.dumps(field) + ":" + json.dumps(value)
    content += "," + json.dumps(field) + ":" + json.dumps(value) + "}"
    response = client.post(
        OAUTH_PATH + "/register", content=content, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 400 and response.json()["error"] == "invalid_client_metadata"


@pytest.mark.parametrize("kind", ["access_token", "refresh_token"])
def test_revocation_unknown_hint_ignored_but_client_binding_unchanged(client, kind):
    cid, tokens = access(client)
    assert (
        client.post(
            OAUTH_PATH + "/revoke",
            data={
                "token": tokens[kind],
                "client_id": "unrelated-fixture-client",
                "token_type_hint": "unknown-hint",
            },
        ).status_code
        == 200
    )
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert (
        client.post(
            MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=headers
        ).status_code
        == 200
    )
    assert (
        client.post(
            OAUTH_PATH + "/revoke",
            data={
                "token": tokens[kind],
                "client_id": cid,
                "token_type_hint": "unknown-hint",
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=headers
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    "field,bad",
    [("code_verifier", "invalid"), ("redirect_uri", "https://foreign.example.test/callback")],
)
def test_code_core_binding_stays_enforced_with_ignored_token_extensions(client, field, bad):
    values = token_exchange_fixture(client, "authorization_code")
    response = client.post(OAUTH_PATH + "/token", data={**values, field: bad, "issuer": "ignored"})
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"
    # The existing atomic failed-redemption consumption semantics are unchanged.
    assert client.post(OAUTH_PATH + "/token", data=values).status_code == 400


def test_refresh_client_binding_stays_enforced_with_ignored_extensions(client, app):
    values = token_exchange_fixture(client, "refresh_token")
    foreign_client = registered(client)
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    response = client.post(
        OAUTH_PATH + "/token", data={**values, "client_id": foreign_client, "audience": "ignored"}
    )
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"
    assert app.state.local_mcp_store.transaction(lambda state, db: state, write=False) == before
    assert client.post(OAUTH_PATH + "/token", data=values).status_code == 200


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
def test_ignored_token_extension_is_still_bounded(client, app, grant_type):
    values = token_exchange_fixture(client, grant_type)
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    response = client.post(OAUTH_PATH + "/token", data={**values, "audience": "x" * 4097})
    assert response.status_code == 400
    assert app.state.local_mcp_store.transaction(lambda state, db: state, write=False) == before


def test_ignored_registration_metadata_still_bounded_and_malformed_json_rejected(client):
    for raw in (
        json.dumps({"redirect_uris": [REDIRECT], "vendor_extension": "x" * 17000}),
        '{"redirect_uris":'
        + json.dumps([REDIRECT])
        + ',"vendor_extension":'
        + "[" * 2000
        + "0",  # Deliberately unterminated JSON, not merely an unknown nested value.
        '["not-a-registration-object"]',
    ):
        response = client.post(
            OAUTH_PATH + "/register", content=raw, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client_metadata"


def test_initial_connection_requests_full_scopes_but_only_consent_grants(client, app):
    discovery = client.post(MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    requested = re.search(r'scope="([^"]+)"', discovery.headers["www-authenticate"]).group(1)
    assert set(requested.split()) == set(SCOPES)
    assert set(client.get(PRM_PATH).json()["scopes_supported"]) == set(SCOPES)
    cid = registered(client)
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not before["codes"] and not before["tokens"]
    login(client)
    response = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, scope=requested)
    )
    assert response.status_code == 200
    assert "submit, change or cancel orders and activate account policy" in response.text
    assert all(scope in response.text for scope in SCOPES)
    nonce = re.search('name="csrf" value="([^"]+)"', response.text).group(1)
    before_consent = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not before_consent["codes"] and not before_consent["tokens"]
    accepted = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **selection(SCOPES)},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    code = parse_qs(urlsplit(accepted.headers["location"]).query)["code"][0]
    exchanged = client.post(
        OAUTH_PATH + "/token",
        data=dict(
            grant_type="authorization_code",
            client_id=cid,
            resource=ORIGIN + MCP_PATH,
            code=code,
            redirect_uri=REDIRECT,
            code_verifier=VERIFIER,
        ),
    )
    assert exchanged.status_code == 200
    assert set(exchanged.json()["scope"].split()) == set(SCOPES)
    assert not app.state.seen


def test_explicit_readonly_client_and_old_refresh_do_not_gain_initial_scopes(client, app):
    # Explicit read-only consent stands independently of broader discovery defaults.
    cid, tokens = access(client, DEFAULT_SCOPES)
    assert tokens["scope"] == " ".join(DEFAULT_SCOPES)
    family = app.state.local_mcp_store.transaction(
        lambda state, db: state["tokens"][0]["familyId"], write=False
    )
    assert set(client.get(PRM_PATH).json()["scopes_supported"]) == set(SCOPES)
    renewed = client.post(
        OAUTH_PATH + "/token",
        data=dict(
            grant_type="refresh_token",
            client_id=cid,
            resource=ORIGIN + MCP_PATH,
            refresh_token=tokens["refresh_token"],
            ui_locales="zh-CN",
        ),
    )
    assert renewed.status_code == 200
    assert renewed.json()["scope"] == " ".join(DEFAULT_SCOPES)
    rows = app.state.local_mcp_store.transaction(lambda state, db: state["tokens"], write=False)
    assert all(
        item["familyId"] == family and item["scopes"] == list(DEFAULT_SCOPES) for item in rows
    )
    for name in ("local_options_save_plan", "local_options_activate_account"):
        assert rpc(client, renewed.json()["access_token"], name=name).status_code == 403
    assert not app.state.seen


def test_omitted_authorization_scope_requests_full_but_pending_read_consent_stays_read(client, app):
    cid = registered(client)
    login(client)
    pending_read = consent(client, cid, DEFAULT_SCOPES)
    params = authorization_params(cid)
    params.pop("scope")
    response = client.get(OAUTH_PATH + "/authorize", params=params)
    assert response.status_code == 200 and all(scope in response.text for scope in SCOPES)
    accepted = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": pending_read, "decision": "approve", **selection(DEFAULT_SCOPES)},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert accepted.status_code == 303
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert state["codes"][-1]["scopes"] == list(DEFAULT_SCOPES)
    assert not state["tokens"] and not app.state.seen


@pytest.mark.parametrize(
    "scope",
    [
        "local-options:connect local-options:read",
        "local-options:trade",
        "not-a-recognized-code-grant-parameter",
    ],
)
def test_code_grant_scope_extension_cannot_change_confirmed_scopes(client, app, scope):
    values = token_exchange_fixture(client, "authorization_code")
    response = client.post(OAUTH_PATH + "/token", data={**values, "scope": scope})
    assert response.status_code == 200
    assert response.json()["scope"] == " ".join(DEFAULT_SCOPES)
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert state["tokens"][-1]["scopes"] == list(DEFAULT_SCOPES)
    assert not app.state.seen


@pytest.mark.parametrize("original_scopes", [DEFAULT_SCOPES, SCOPES])
def test_refresh_accepts_same_scope_set_reordered_and_preserves_grant(client, app, original_scopes):
    cid, tokens = access(client, original_scopes)
    response = client.post(
        OAUTH_PATH + "/token",
        data=dict(
            grant_type="refresh_token",
            client_id=cid,
            resource=ORIGIN + MCP_PATH,
            refresh_token=tokens["refresh_token"],
            scope=" ".join(reversed(original_scopes)),
            audience="ignored-extension",
        ),
    )
    assert response.status_code == 200
    assert response.json()["scope"] == " ".join(original_scopes)
    state = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert all(row["scopes"] == list(original_scopes) for row in state["tokens"])
    assert state["tokens"][0]["refreshStatus"] == "used"
    assert state["tokens"][1]["refreshStatus"] == "active"
    assert not app.state.seen


@pytest.mark.parametrize(
    "original_scopes,requested",
    [
        (DEFAULT_SCOPES, " ".join(SCOPES)),
        (DEFAULT_SCOPES, "local-options:connect"),
        (DEFAULT_SCOPES, "local-options:connect unknown"),
        (SCOPES, " ".join(DEFAULT_SCOPES)),
    ],
)
def test_refresh_rejects_changed_scope_without_consumption_or_wider_access(
    client, app, original_scopes, requested
):
    cid, tokens = access(client, original_scopes)
    values = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
    )
    before = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    response = client.post(OAUTH_PATH + "/token", data={**values, "scope": requested})
    assert response.status_code == 400 and response.json()["error"] == "invalid_scope"
    assert app.state.local_mcp_store.transaction(lambda state, db: state, write=False) == before
    good = client.post(OAUTH_PATH + "/token", data={**values, "scope": " ".join(original_scopes)})
    assert good.status_code == 200 and good.json()["scope"] == " ".join(original_scopes)
    assert not app.state.seen


def test_replayed_refresh_still_revokes_family_even_with_changed_scope(client):
    cid, tokens = access(client)
    values = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
    )
    child = client.post(OAUTH_PATH + "/token", data=values).json()
    replay = client.post(OAUTH_PATH + "/token", data={**values, "scope": " ".join(SCOPES)})
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    assert rpc(client, child["access_token"]).status_code == 401


def test_same_scope_refresh_is_atomic_and_replay_revokes_child(client):
    cid, tokens = access(client)
    values = dict(
        grant_type="refresh_token",
        client_id=cid,
        resource=ORIGIN + MCP_PATH,
        refresh_token=tokens["refresh_token"],
        scope=" ".join(reversed(DEFAULT_SCOPES)),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda _: client.post(OAUTH_PATH + "/token", data=values), range(2))
        )
    assert sorted(response.status_code for response in responses) == [200, 400]
    child = next(response.json() for response in responses if response.status_code == 200)
    assert child["scope"] == " ".join(DEFAULT_SCOPES)
    assert rpc(client, child["access_token"]).status_code == 401


class ConsentHTMLParser(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.inputs = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            self.inputs.append(dict(attrs))


def test_all_available_scopes_are_selectable_but_optional_defaults_are_empty(client, app):
    cid = registered(client)
    login(client)
    response = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, scope=" ".join(DEFAULT_SCOPES))
    )
    inputs = ConsentHTMLParser(response.text).inputs
    boxes = [item for item in inputs if item.get("type") == "checkbox"]
    assert {item["name"] for item in boxes} == {"scope_" + scope for scope in SCOPES}
    assert [item["name"] for item in boxes if "checked" in item] == ["scope_local-options:connect"]
    assert [item["name"] for item in boxes if "disabled" in item] == ["scope_local-options:connect"]
    data = {item["name"]: item["value"] for item in inputs if item.get("type") == "hidden"}
    # Actual native form defaults: only the mandatory connect capability.
    result = client.post(
        OAUTH_PATH + "/authorize",
        data={**data, "decision": "approve"},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert result.status_code == 303
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert saved["codes"][-1]["scopes"] == ["local-options:connect"]
    assert not saved["tokens"]


def test_explicit_additional_selection_returns_exact_scope_receipt(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, DEFAULT_SCOPES)
    selected = ["local-options:connect", "local-options:prepare"]
    result = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **selection(selected)},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert result.status_code == 303
    code = parse_qs(urlsplit(result.headers["location"]).query)["code"][0]
    tokens = client.post(
        OAUTH_PATH + "/token",
        data=dict(
            grant_type="authorization_code",
            client_id=cid,
            resource=ORIGIN + MCP_PATH,
            redirect_uri=REDIRECT,
            code=code,
            code_verifier=VERIFIER,
        ),
    )
    assert tokens.status_code == 200
    assert tokens.json()["scope"].split() == selected
    assert rpc(client, tokens.json()["access_token"]).status_code == 403
    assert not app.state.seen


@pytest.mark.parametrize(
    "bad",
    [
        {},
        selection(["local-options:read"]),
        {"scope_local-options:connect": "0"},
        {"scope_strategy-studio:market-data-admin": "1"},
        {"scope": "local-options:trade"},
    ],
)
def test_invalid_selection_never_creates_code_or_grant(client, app, bad):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid)
    result = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **bad},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert result.status_code == 400
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not saved["codes"] and not saved["tokens"]


@pytest.mark.parametrize(
    "scope", ["", "local-options:read", "strategy-studio:connect", ["local-options:connect"]]
)
def test_registration_scope_ceiling_validation(client, scope):
    result = client.post(
        OAUTH_PATH + "/register", json={"redirect_uris": [REDIRECT], "scope": scope}
    )
    assert result.status_code == 400


def test_client_scope_ceiling_restricts_offer_and_rejects_forged_selection(client, app):
    registered_response = client.post(
        OAUTH_PATH + "/register",
        json={"redirect_uris": [REDIRECT], "scope": " ".join(DEFAULT_SCOPES)},
    )
    assert registered_response.status_code == 201
    cid = registered_response.json()["client_id"]
    login(client)
    shown = client.get(OAUTH_PATH + "/authorize", params=authorization_params(cid))
    assert shown.status_code == 200
    assert "scope_local-options:trade" not in shown.text
    excessive = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, scope=" ".join(SCOPES))
    )
    assert excessive.status_code == 400
    nonce = consent(client, cid)
    result = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **selection(SCOPES)},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert result.status_code == 400
    assert not app.state.local_mcp_store.transaction(lambda state, db: state["codes"], write=False)


@pytest.mark.parametrize("change", ["client-disabled", "client-ceiling", "native-entitlement"])
def test_offer_is_not_authority_after_policy_changes(client, app, change):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid)
    if change == "native-entitlement":
        state = app.state.license_manager.load_state()
        state["runtime_lease"]["entitlements"]["local_trading.enabled"] = False
        app.state.license_manager.save_state(state)
    else:

        def update(state, db):
            item = next(c for c in state["clients"] if c["client_id"] == cid)
            if change == "client-disabled":
                item["status"] = "revoked"
            else:
                item["scope"] = " ".join(DEFAULT_SCOPES)

        app.state.local_mcp_store.transaction(update)
    result = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **selection(SCOPES)},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert result.status_code == (303 if change == "native-entitlement" else 400)
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert bool(saved["codes"]) == (change == "native-entitlement")
    assert not saved["tokens"]


def test_cloud_entitlements_do_not_limit_local_consent_offer(client, app):
    cid = registered(client)
    login(client)
    state = app.state.license_manager.load_state()
    state["runtime_lease"]["entitlements"]["local_trading.enabled"] = False
    app.state.license_manager.save_state(state)
    shown = client.get(
        OAUTH_PATH + "/authorize", params=authorization_params(cid, scope=" ".join(SCOPES))
    )
    assert shown.status_code == 200
    boxes = [x for x in ConsentHTMLParser(shown.text).inputs if x.get("type") == "checkbox"]
    assert {x["name"] for x in boxes} == {"scope_" + scope for scope in SCOPES}


def test_cancel_with_checked_permissions_and_duplicate_submission_issues_nothing(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid)
    values = {"csrf": nonce, "decision": "deny", **selection(SCOPES)}
    result = client.post(
        OAUTH_PATH + "/authorize", data=values, headers={"Origin": ORIGIN}, follow_redirects=False
    )
    assert result.status_code == 303
    assert parse_qs(urlsplit(result.headers["location"]).query)["error"] == ["access_denied"]
    replay = client.post(
        OAUTH_PATH + "/authorize",
        data={**values, "decision": "approve"},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert replay.status_code == 400
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not saved["codes"] and not saved["tokens"]


def test_pre_upgrade_pending_consent_cannot_gain_new_offer(client, app):
    cid = registered(client)
    login(client)
    nonce = consent(client, cid, DEFAULT_SCOPES)
    # Records from the previous release have no offeredScopes field.
    def legacy_record(state, db):
        state['consents'][-1]['values'].pop('offeredScopes')
    app.state.local_mcp_store.transaction(legacy_record)
    result = client.post(OAUTH_PATH + '/authorize', data={'csrf': nonce, 'decision': 'approve', **selection(SCOPES)}, headers={'Origin': ORIGIN}, follow_redirects=False)
    assert result.status_code == 400
    assert not app.state.local_mcp_store.transaction(lambda state, db: state['codes'], write=False)


def test_duplicate_selection_field_and_query_injection_fail_closed(client, app):
    cid = registered(client)
    login(client)
    shown = client.get(OAUTH_PATH + '/authorize', params={**authorization_params(cid), 'scope_local-options:trade': '1', 'decision': 'approve'})
    assert shown.status_code == 200
    inputs = ConsentHTMLParser(shown.text).inputs
    assert not any(x.get('name') == 'decision' for x in inputs)
    assert not any(x.get('name') == 'scope_local-options:trade' and 'checked' in x for x in inputs)
    nonce = next(x['value'] for x in inputs if x.get('name') == 'csrf')
    from urllib.parse import urlencode
    raw = urlencode({'csrf': nonce, 'decision': 'approve', **selection(DEFAULT_SCOPES)}) + '&scope_local-options%3Aread=1'
    result = client.post(OAUTH_PATH + '/authorize', content=raw, headers={'Origin': ORIGIN, 'Content-Type': 'application/x-www-form-urlencoded'}, follow_redirects=False)
    assert result.status_code == 400
    saved = app.state.local_mcp_store.transaction(lambda state, db: state, write=False)
    assert not saved['codes'] and not saved['tokens']


@pytest.mark.parametrize('name', ['algorithm_providers', 'gex_price_result'])
def test_provider_catalog_read_scope_http_regression(client, app, name):
    _, connect = access(client, ('local-options:connect',))
    denied = rpc(client, connect['access_token'], name='local_options_' + name)
    assert denied.status_code == 403
    assert 'local-options:read' in denied.headers['www-authenticate']
    assert app.state.seen == []
    _, allowed = access(client, DEFAULT_SCOPES)
    assert rpc(client, allowed['access_token'], name='local_options_' + name).status_code == 200
    assert len(app.state.seen) == 1
    unknown = rpc(client, allowed['access_token'], name='local_options_unknown_algorithm_providers')
    assert unknown.status_code == 403
    assert len(app.state.seen) == 1


def test_gex_price_prepare_scope_http_regression(client, app):
    _, readonly = access(client, DEFAULT_SCOPES)
    denied = rpc(client, readonly['access_token'], name='local_options_gex_price_advice')
    assert denied.status_code == 403
    assert 'local-options:prepare' in denied.headers['www-authenticate']
    assert app.state.seen == []
    _, prepare = access(client, ('local-options:connect', 'local-options:prepare'))
    assert rpc(client, prepare['access_token'], name='local_options_gex_price_advice').status_code == 200
    assert len(app.state.seen) == 1


def test_unbound_local_mcp_login_consent_and_revocation(client, app):
    manager = app.state.license_manager
    state = manager.load_state()
    state.update(environment_id=None, runtime_lease=None, cloud_authorization={"enabled": False})
    manager.save_state(state)
    cid, tokens = access(client, DEFAULT_SCOPES)
    assert rpc(client, tokens["access_token"]).status_code == 200
    client.post(OAUTH_PATH + "/revoke", data={"token": tokens["access_token"], "client_id": cid})
    assert rpc(client, tokens["access_token"]).status_code == 401


def test_verify_reuses_parsed_inputs_and_observes_old_worker_revocation(client, app, monkeypatch):
    from unittest.mock import Mock

    _, tokens = access(client)
    token = tokens['access_token']
    store = app.state.local_mcp_store
    read = Mock(wraps=store._decode_state)
    monkeypatch.setattr(store, '_decode_state', read)
    assert rpc(client, token).status_code == 200
    assert read.call_count == 1
    # A separate app worker can hold a RESERVED write lock. New MCP calls
    # must still authorize against the previous committed version.
    with store.sessions._transaction() as db:
        assert rpc(client, token).status_code == 200
        assert read.call_count == 1
        state = json.loads(db.execute('SELECT payload FROM local_mcp_oauth WHERE id=1').fetchone()[0])
        state['tokens'][0]['refreshStatus'] = 'revoked'
        db.execute('UPDATE local_mcp_oauth SET payload=? WHERE id=1', (json.dumps(state),))
    assert rpc(client, token).status_code == 401
    assert read.call_count == 2
