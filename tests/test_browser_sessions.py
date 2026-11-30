from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from ati_shared_sdk.common.http_security import InvalidTokenError, create_access_token, verify_token
from src.server import browser_sessions as sessions
from src.server.config import AppSettings, load_app_settings
from src.server.middleware import AuthMiddleware, CredentialedWildcardCORSMiddleware
from src.server.routes import auth, websocket as websocket_routes
from src.server.websocket import WebSocketHub

ORIGIN = "https://trading.example.test"
LOGIN_HEADERS = {"Origin": ORIGIN, "X-ATI-Client": "browser"}
HEADERS = {"Origin": ORIGIN, "X-ATI-CSRF": "1"}
LOGIN = {"username": "synthetic-admin", "password": "synthetic-password"}


@pytest.fixture
def settings(tmp_path):
    return AppSettings(admin_username=LOGIN["username"], admin_password=LOGIN["password"],
                       jwt_secret="synthetic-key", token_expire_minutes=120,
                       browser_session_db_path=str(tmp_path / "browser.sqlite3"))


@pytest.fixture
def app(settings, monkeypatch, tmp_path):
    from ati_shared_sdk.common import user_preferences
    monkeypatch.setenv("USER_PREFERENCES_PATH", str(tmp_path / "preferences.json"))
    monkeypatch.setattr(user_preferences, "_REPOSITORY", None)
    app = FastAPI()
    app.state.settings = settings
    app.state.auth_optional = False
    app.state.websocket_hub = WebSocketHub()
    from types import SimpleNamespace
    app.state.license_manager = SimpleNamespace(is_eula_accepted=lambda username: True)
    app.add_middleware(AuthMiddleware, secret=settings.jwt_secret, exempt_paths=("/api/login", "/login"))
    for router in (auth.public_router, auth.router, auth.compat_public_router, auth.compat_router, websocket_routes.router):
        app.include_router(router)
    return app


@pytest.fixture
def client(app):
    with TestClient(app, base_url=ORIGIN) as client:
        yield client


def login(client):
    response = client.post("/api/login", json=LOGIN, headers=LOGIN_HEADERS)
    assert response.status_code == 200
    return response


def test_cookie_and_browser_access(client, app):
    response = login(client)
    cookie = response.headers["set-cookie"]
    for flag in ("HttpOnly", "Secure", "Path=/api/auth", "SameSite=lax", "Max-Age=604800"):
        assert flag in cookie
    assert "Domain=" not in cookie
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"access_token", "token_type", "expires_in"}
    access = response.json()["access_token"]
    claims = sessions.verify_trading_access(app, access, app.state.settings.jwt_secret)
    assert claims["aud"] == sessions.AUDIENCE and claims["exp"] - claims["iat"] == 900
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code == 200
    refresh = client.cookies.get(sessions.COOKIE_NAME)
    assert refresh not in json.dumps(response.json())
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {refresh}"}).status_code == 401
    with pytest.raises(InvalidTokenError):
        verify_token(access, app.state.settings.jwt_secret)


def test_screener_binding_writes_accept_the_gateway_session_exchange(client, app, settings, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from src.server.routes import strategy_spec as proxy
    from src.strategy_spec_service import application
    from src.strategy_spec_service.screener_bindings import ScreenerBindings

    monkeypatch.setattr(application, "_load_strategy_spec_env", lambda: {"JWT_SECRET": settings.jwt_secret})
    upstream = application.create_app()
    upstream.state.strategy_spec_repository = object()
    upstream.state.screener_execution = SimpleNamespace(
        require_available=lambda: None,
        native=SimpleNamespace(definition=AsyncMock(return_value={"definition_hash": "fixture"})),
    )
    save = AsyncMock(return_value={"items": [{"bindingId": "fixture", "enabled": True}]})
    pause = AsyncMock(return_value={"items": [{"bindingId": "fixture", "enabled": False}]})
    monkeypatch.setattr(ScreenerBindings, "save", save)
    monkeypatch.setattr(ScreenerBindings, "set_enabled", pause)
    monkeypatch.setattr(proxy, "require_service_license", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "cloud_context_headers_from_request", lambda request: {})
    monkeypatch.setattr(proxy, "_resolve_service_url", AsyncMock(return_value=("http://strategy-spec.test", 5, None)))
    async_client = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.ASGITransport(app=upstream), **kwargs,
    ))
    app.include_router(proxy.router)

    path = "/spec/screener-bindings"
    body = {"screenerId": "fixture", "packageId": 1, "versionId": 2}
    reader = create_access_token("reader", secret=settings.jwt_secret, expire_minutes=5, roles=["reader"])
    assert client.post(path, json=body).status_code == 401
    assert client.post(path, json=body, headers={"Authorization": f"Bearer {reader}"}).status_code == 403
    save.assert_not_awaited()

    browser_token = login(client).json()["access_token"]
    headers = {"Authorization": f"Bearer {browser_token}"}
    spec_client = TestClient(upstream)
    assert spec_client.post(path, json=body, headers=headers).status_code == 401
    save.assert_not_awaited()

    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 200, (response.json(), response.headers.get("X-Auth-Token-Verified"))
    assert response.json()["items"][0]["enabled"] is True
    assert spec_client.post(path, json=body, headers={"Authorization": f"Bearer {reader}"}).status_code == 403
    save.assert_awaited_once()

    response = client.patch(f"{path}/fixture", json={"enabled": False, "expectedRevision": 1}, headers=headers)
    assert response.status_code == 200, response.json()
    assert response.json()["items"][0]["enabled"] is False
    pause.assert_awaited_once()


def test_legacy_ttl(client, settings):
    response = client.post("/api/login", json=LOGIN)
    assert response.status_code == 200 and "set-cookie" not in response.headers
    claims = verify_token(response.json()["access_token"], settings.jwt_secret)
    assert response.json()["expires_in"] == 7200 and claims["exp"] - claims["iat"] == 7200


@pytest.mark.parametrize("case,reason", [
    ("missing_cookie", "refresh_cookie_missing"),
    ("invalid_cookie", "refresh_credential_invalid"),
    ("missing_store_row", "session_missing_or_expired"),
    ("revoked", "session_revoked"),
    ("identity_changed", "session_identity_changed"),
    ("idle_expired", "session_idle_expired"),
    ("consumed_parent", "refresh_replay_rejected"),
])
def test_refresh_failure_logs_only_static_reason(client, app, settings, tmp_path,
                                                monkeypatch, caplog, case, reason):
    import logging
    login(client)
    token = client.cookies.get(sessions.COOKIE_NAME)
    store = sessions.get_session_store(app)
    now = int(sessions.time.time())
    client.cookies.clear()
    if case == "invalid_cookie":
        token = "synthetic-private-cookie-sentinel"
    elif case == "missing_store_row":
        app.state.browser_session_store = sessions.BrowserSessionStore(tmp_path / "empty.sqlite3")
    elif case == "revoked":
        store.revoke(token, settings)
    elif case == "identity_changed":
        app.state.settings = replace(settings, admin_password="synthetic-changed-password")
    elif case == "idle_expired":
        monkeypatch.setattr(sessions.time, "time", lambda: now + 8 * 86400)
    elif case == "consumed_parent":
        store.refresh(token, settings)
        monkeypatch.setattr(sessions.time, "time", lambda: now + sessions.GRACE_SECONDS + 1)
    if case != "missing_cookie":
        client.cookies.set(sessions.COOKIE_NAME, token, path=sessions.COOKIE_PATH)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        response = client.post("/api/auth/refresh", headers=HEADERS)
    assert response.status_code == 401
    assert response.json() == {"detail": {"code": "refresh_invalid"}}
    assert "set-cookie" not in response.headers
    records = [r for r in caplog.records if r.getMessage() == "browser_session.refresh_rejected"]
    assert len(records) == 1 and records[0].reason == reason
    assert records[0].status_code == 401 and records[0].exc_info is None
    for private in (token, LOGIN["username"], LOGIN["password"], settings.jwt_secret, str(tmp_path)):
        assert private not in caplog.text


@pytest.mark.parametrize("error_type,status_code,reason", [
    (sessions.RefreshInvalid, 401, "refresh_invalid"),
    (sessions.SessionUnavailable, 503, "store_unavailable"),
])
def test_refresh_diagnostics_never_log_exception_text(client, app, monkeypatch, caplog,
                                                      error_type, status_code, reason):
    login(client)
    def fail(*args):
        error = error_type("synthetic-private-exception-sentinel")
        error.reason = "synthetic-private-category-sentinel"
        raise error
    monkeypatch.setattr(sessions.get_session_store(app), "refresh", fail)
    caplog.clear()
    response = client.post("/api/auth/refresh", headers=HEADERS)
    assert response.status_code == status_code
    records = [r for r in caplog.records if r.getMessage() == "browser_session.refresh_rejected"]
    assert len(records) == 1 and records[0].reason == reason
    assert "synthetic-private" not in caplog.text and records[0].exc_info is None


@pytest.mark.parametrize("headers", [{}, {"Origin": "null", "X-ATI-CSRF": "1"},
    {"Origin": "https://evil.test", "X-ATI-CSRF": "1"},
    {"Origin": ORIGIN + ".evil.test", "X-ATI-CSRF": "1"},
    {"Origin": "https://sibling.example.test", "X-ATI-CSRF": "1"},
    {"Origin": ORIGIN}, {**HEADERS, "Sec-Fetch-Site": "cross-site"}])
def test_csrf_rejection_keeps_cookie(client, headers):
    login(client)
    response = client.post("/api/auth/refresh", headers=headers)
    assert response.status_code == 403 and "set-cookie" not in response.headers
    assert client.post("/api/auth/refresh", headers=HEADERS).status_code == 200


def test_wildcard_cors_not_auth_authorization(app):
    app.add_middleware(CredentialedWildcardCORSMiddleware, allow_methods=["*"], allow_headers=["*"])
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post("/api/login", json=LOGIN, headers={"X-ATI-Client": "browser", "Origin": "https://evil.test"})
        assert response.status_code == 403 and "set-cookie" not in response.headers


def test_exact_allowlist_and_loopback_only_insecure_cookie(settings, app):
    app.state.settings = replace(settings, browser_auth_allowed_origins=("https://ui.example.test",))
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post("/api/login", json=LOGIN, headers={"X-ATI-Client": "browser", "Origin": "https://ui.example.test"}).status_code == 200
    app.state.settings = replace(settings, browser_cookie_secure=False)
    for origin, expected in (("http://localhost", 200), ("http://remote.example.test", 403)):
        with TestClient(app, base_url=origin) as client:
            response = client.post("/api/login", json=LOGIN, headers={"X-ATI-Client": "browser", "Origin": origin})
            assert response.status_code == expected
            if expected == 200:
                assert "; Secure" not in response.headers["set-cookie"]


def test_expired_access_and_browser_restart(client, app, monkeypatch):
    access = login(client).json()["access_token"]
    now = int(sessions.time.time())
    monkeypatch.setattr(sessions.time, "time", lambda: now + 901)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code == 401
    with TestClient(app, base_url=ORIGIN) as restarted:
        restarted.cookies.update(client.cookies)
        response = restarted.post("/api/auth/refresh", headers=HEADERS)
        assert response.status_code == 200
        assert restarted.get("/api/auth/me", headers={"Authorization": "Bearer " + response.json()["access_token"]}).status_code == 200
    with TestClient(app, base_url=ORIGIN) as fresh:
        assert fresh.post("/api/auth/refresh", headers=HEADERS).status_code == 401


def test_atomic_rotation_retries_fixed_access_and_hash_only(settings, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: sessions.BrowserSessionStore(settings.browser_session_db_path).refresh(initial.refresh_token, settings), range(8)))
    child = results[0]
    assert len({item.refresh_token for item in results}) == 1
    assert child.refresh_token != initial.refresh_token
    access, _ = sessions.create_browser_access(settings, child)
    monkeypatch.setattr(sessions.time, "time", lambda: now + 5)
    for raw in (initial.refresh_token, child.refresh_token):
        retried = store.refresh(raw, settings)
        assert retried == child
        assert sessions.create_browser_access(settings, retried)[0] == access
        assert retried.idle_expires == initial.idle_expires
    with sqlite3.connect(settings.browser_session_db_path) as db:
        dump = "\n".join(db.iterdump())
        assert db.execute("SELECT count(*) FROM browser_session").fetchone()[0] == 1
    assert initial.refresh_token not in dump and child.refresh_token not in dump and LOGIN["password"] not in dump
    assert os.stat(settings.browser_session_db_path).st_mode & 0o777 == 0o600


def test_consumed_parent_replay_revokes(settings, monkeypatch):
    now = int(sessions.time.time())
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    child = store.refresh(initial.refresh_token, settings)
    monkeypatch.setattr(sessions.time, "time", lambda: now + sessions.GRACE_SECONDS)
    for raw in (initial.refresh_token, child.refresh_token):
        with pytest.raises(sessions.RefreshInvalid):
            store.refresh(raw, settings)
    with pytest.raises(sessions.RefreshInvalid):
        store.validate(initial.sid, settings)


def test_forged_refresh_cannot_revoke(settings):
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    with pytest.raises(sessions.RefreshInvalid):
        store.refresh(initial.refresh_token[:-1] + "!", settings)
    assert store.validate(initial.sid, settings).sid == initial.sid


def test_idle_sliding_absolute_bound_and_bounded_storage(settings, monkeypatch):
    now = int(sessions.time.time())
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    token = initial.refresh_token
    for day in (6, 12, 18, 24, 29):
        monkeypatch.setattr(sessions.time, "time", lambda: now + day * 86400)
        child = store.refresh(token, settings)
        assert child.idle_expires == min(now + (day + 7) * 86400, initial.absolute_expires)
        assert child.absolute_expires == initial.absolute_expires
        token = child.refresh_token
    with sqlite3.connect(settings.browser_session_db_path) as db:
        assert db.execute("SELECT count(*) FROM browser_session").fetchone()[0] == 1
    monkeypatch.setattr(sessions.time, "time", lambda: initial.absolute_expires)
    with pytest.raises(sessions.RefreshInvalid):
        store.refresh(token, settings)


def test_logout_race_cannot_resurrect(settings):
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    def refresh():
        try:
            return store.refresh(initial.refresh_token, settings)
        except sessions.RefreshInvalid:
            return None
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(refresh)
        second = executor.submit(lambda: sessions.BrowserSessionStore(settings.browser_session_db_path).revoke(initial.refresh_token, settings))
        result = first.result()
        second.result()
    with pytest.raises(sessions.RefreshInvalid):
        store.validate(initial.sid, settings)
    if result:
        with pytest.raises(sessions.RefreshInvalid):
            store.refresh(result.refresh_token, settings)


def test_password_change_permanently_revokes(settings):
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    with pytest.raises(sessions.RefreshInvalid):
        store.validate(initial.sid, replace(settings, admin_password="changed-synthetic-password"))
    with pytest.raises(sessions.RefreshInvalid):
        store.refresh(initial.refresh_token, settings)


def test_logout_revokes_both_and_is_idempotent(client, app):
    access = login(client).json()["access_token"]
    old_refresh = client.cookies.get(sessions.COOKIE_NAME)
    response = client.post("/api/auth/logout", headers=HEADERS)
    assert response.status_code == 204 and "Max-Age=0" in response.headers["set-cookie"]
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code == 401
    assert client.post("/api/auth/logout", headers=HEADERS).status_code == 204
    response = client.post("/api/auth/refresh", headers={**HEADERS, "Cookie": f"{sessions.COOKIE_NAME}={old_refresh}"})
    assert response.status_code == 401 and "set-cookie" not in response.headers


def test_unavailable_is_503_preserves_cookie(client, app, monkeypatch):
    access = login(client).json()["access_token"]
    store = sessions.get_session_store(app)
    def unavailable(*args):
        raise sessions.SessionUnavailable()
    monkeypatch.setattr(store, "refresh", unavailable)
    response = client.post("/api/auth/refresh", headers=HEADERS)
    assert response.status_code == 503 and "set-cookie" not in response.headers
    assert client.cookies.get(sessions.COOKIE_NAME)
    monkeypatch.setattr(store, "validate", unavailable)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code == 503


def test_ws_first_frame_logout_closes(client):
    access = login(client).json()["access_token"]
    with client.websocket_connect(ORIGIN.replace("https", "wss") + "/ws/events", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "auth", "token": access})
        assert ws.receive_json()["type"] == "welcome"
        assert client.post("/api/auth/logout", headers=HEADERS).status_code == 204
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_ws_expiry_before_command(client, monkeypatch):
    access = login(client).json()["access_token"]
    with client.websocket_connect(ORIGIN.replace("https", "wss") + "/ws/events", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "auth", "token": access})
        assert ws.receive_json()["type"] == "welcome"
        now = sessions.time.time()
        monkeypatch.setattr(sessions.time, "time", lambda: now + 901)
        ws.send_json({"action": "subscribe", "topics": ["auth.current"]})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_browser_query_rejected_legacy_supported(client, settings):
    access = login(client).json()["access_token"]
    with client.websocket_connect("/ws/events?token=" + access, headers={"Origin": ORIGIN}) as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    token = create_access_token("legacy", secret=settings.jwt_secret, expire_minutes=2)
    with client.websocket_connect("/ws/events?token=" + token) as ws:
        assert ws.receive_json()["username"] == "legacy"


def test_configuration_bounds():
    settings = load_app_settings({"TOKEN_EXPIRE_MINUTES": "120", "BROWSER_ACCESS_MINUTES": "900", "BROWSER_AUTH_ALLOWED_ORIGINS": ORIGIN})
    assert settings.token_expire_minutes == 120 and settings.browser_access_minutes == 15
    assert settings.browser_auth_allowed_origins == (ORIGIN,)


def test_auth_errors_never_cache(client, app, monkeypatch):
    cases = [
        client.post("/api/login", json={**LOGIN, "password": "incorrect"}, headers=LOGIN_HEADERS),
        client.post("/api/auth/refresh", headers=HEADERS),
        client.post("/api/auth/refresh", headers={"Origin": "null"}),
        client.post("/api/login", json={}, headers=LOGIN_HEADERS),
    ]
    login(client)
    def unavailable(*args):
        raise sessions.SessionUnavailable()
    monkeypatch.setattr(sessions.get_session_store(app), "refresh", unavailable)
    cases.append(client.post("/api/auth/refresh", headers=HEADERS))
    assert [item.status_code for item in cases] == [403, 401, 403, 422, 503]
    assert all(item.headers.get("cache-control") == "no-store" for item in cases)
    assert all(item.headers.get("pragma") == "no-cache" for item in cases)


def test_secure_cookie_remote_plaintext_is_explicit_error(app):
    with TestClient(app, base_url="http://remote.example.test") as client:
        response = client.post("/api/login", json=LOGIN, headers={"X-ATI-Client": "browser", "Origin": "http://remote.example.test"})
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "secure_transport_required"
        assert "set-cookie" not in response.headers


@pytest.mark.asyncio
async def test_websocket_bounded_validation_lease_and_fresh_commands(settings, monkeypatch):
    from types import SimpleNamespace
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    app = SimpleNamespace(state=SimpleNamespace(settings=settings, browser_session_store=store,
        license_manager=SimpleNamespace(is_eula_accepted=lambda username: True)))
    closed = []
    class Socket:
        state = SimpleNamespace(browser_session_id=initial.sid, browser_access_expires=initial.access_expires)
        async def close(self, **kwargs):
            closed.append(kwargs)
    ws = Socket()
    ws.app = app
    calls = []
    real_validate = store.validate
    def validate(*args):
        calls.append(True)
        return real_validate(*args)
    monkeypatch.setattr(store, "validate", validate)
    for _ in range(100):
        assert await sessions.guard_browser_websocket(ws)
    assert len(calls) == 1
    assert await sessions.guard_browser_websocket(ws, force=True)
    assert len(calls) == 2
    store.revoke(initial.refresh_token, settings)
    # A fresh command is never authorized on the outbound lease.
    assert not await sessions.guard_browser_websocket(ws, force=True)
    assert closed[-1]["code"] == 4401


def test_ws_rejects_commands_before_authentication_and_bad_origin(client):
    login(client)
    for origin in (ORIGIN, "https://evil.test"):
        with client.websocket_connect(ORIGIN.replace("https", "wss") + "/ws/events", headers={"Origin": origin}) as ws:
            ws.send_json({"action": "subscribe", "topics": ["auth.current"]})
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401


def test_long_rotation_history_can_revoke_without_tombstones(settings, monkeypatch):
    now = int(sessions.time.time())
    monkeypatch.setattr(sessions.time, "time", lambda: now)
    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    original = store.create(settings)
    latest = original
    for step in range(30):
        monkeypatch.setattr(sessions.time, "time", lambda: now + step * 11)
        latest = store.refresh(latest.refresh_token, settings)
    with sqlite3.connect(settings.browser_session_db_path) as db:
        assert db.execute("SELECT count(*) FROM browser_session").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 1
    with pytest.raises(sessions.RefreshInvalid):
        store.refresh(original.refresh_token, settings)
    with pytest.raises(sessions.RefreshInvalid):
        store.refresh(latest.refresh_token, settings)


def test_browser_strategy_proxy_exchanges_only_to_same_principal_bounded_ttl(client, app, monkeypatch):
    import httpx
    from src.server.routes import strategy_spec
    app.include_router(strategy_spec.compat_router)
    monkeypatch.setattr(strategy_spec, "require_service_license", lambda *a, **k: None)
    monkeypatch.setattr(strategy_spec, "cloud_context_headers_from_request", lambda *a: {})
    async def resolve(*args):
        return "http://synthetic-strategy-service", 1, None
    monkeypatch.setattr(strategy_spec, "_resolve_service_url", resolve)
    captured = []
    real_response = httpx.Response
    class Upstream:
        def __init__(self, **kwargs):
            assert kwargs["base_url"] == "http://synthetic-strategy-service"
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        async def request(self, *args, **kwargs):
            captured.append(kwargs["headers"])
            return real_response(200, json={"ok": True})
    monkeypatch.setattr(strategy_spec.httpx, "AsyncClient", Upstream)
    access = login(client).json()["access_token"]
    original = sessions.verify_trading_access(app, access, app.state.settings.jwt_secret)
    response = client.get("/api/specs/test-proxy", headers={"Authorization": "Bearer " + access})
    assert response.status_code == 200
    outbound = captured[-1]["Authorization"].removeprefix("Bearer ")
    assert outbound != access and "cookie" not in captured[-1]
    claims = verify_token(outbound, app.state.settings.jwt_secret)
    assert claims["sub"] == original["sub"] and claims["roles"] == original["roles"]
    assert claims["exp"] - claims["iat"] <= 60 and claims["exp"] <= original["exp"]
    legacy = create_access_token("legacy", secret=app.state.settings.jwt_secret, expire_minutes=2)
    response = client.get("/api/specs/test-proxy", headers={"Authorization": "Bearer " + legacy})
    assert response.status_code == 200
    assert captured[-1]["authorization"] == "Bearer " + legacy


def test_browser_options_proxy_preserves_identity_and_rejects_revoked_session(client, app, monkeypatch):
    from tests.product_fixture import authorize_products
    from tests.license_redis import make_license_manager
    app.state.license_manager=make_license_manager('browser-options')
    fixture=authorize_products(app.state.license_manager,monkeypatch)
    fixture['eula']['records']=[dict(username=name,version=fixture['eula']['current_version']) for name in (app.state.settings.admin_username,'legacy')]
    app.state.license_manager.save_state(fixture)
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import httpx
    from src.server.routes import options

    app.include_router(options.router)
    monkeypatch.setattr(options, "require_runtime_entitlement", lambda *a, **k: None)
    app.state.options_service_resolver = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://synthetic-options")))
    captured = []
    def upstream(request):
        captured.append(request)
        return httpx.Response(200, json={"items": []})
    app.state.options_service_transport = httpx.MockTransport(upstream)
    access = login(client).json()["access_token"]
    original = sessions.verify_trading_access(app, access, app.state.settings.jwt_secret)
    headers = {"Authorization": "Bearer " + access}
    assert client.get("/options-api/v1/imports", headers=headers).status_code == 200
    outbound = captured[-1].headers["authorization"].removeprefix("Bearer ")
    claims = verify_token(outbound, app.state.settings.jwt_secret)
    assert outbound != access and "cookie" not in captured[-1].headers
    assert claims["sub"] == original["sub"] and claims["roles"] == original["roles"]
    assert 0 < claims["exp"] - claims["iat"] <= 60 and claims["exp"] <= original["exp"]

    # Exchange never extends a nearly expired browser access token.
    with monkeypatch.context() as clock:
        clock.setattr(options.time, "time", lambda: original["exp"] - 12)
        assert client.get("/options-api/v1/imports", headers=headers).status_code == 200
        bounded = verify_token(captured[-1].headers["authorization"].removeprefix("Bearer "), app.state.settings.jwt_secret)
        assert bounded["exp"] - bounded["iat"] <= 12

    sessions.get_session_store(app).revoke(client.cookies.get(sessions.COOKIE_NAME), app.state.settings)
    before = len(captured)
    assert client.get("/options-api/v1/imports", headers=headers).status_code == 401
    assert len(captured) == before
    legacy = create_access_token("legacy", secret=app.state.settings.jwt_secret, expire_minutes=2)
    # Isolate entitlement lookup; the original legacy bearer is still forwarded.
    monkeypatch.setattr(options, "require_runtime_entitlement", lambda *a, **k: None)
    assert client.get("/options-api/v1/imports", headers={"Authorization": "Bearer " + legacy}).status_code == 200
    assert captured[-1].headers["authorization"] == "Bearer " + legacy


def test_missing_or_corrupt_refresh_never_revokes_other_family(client, app):
    access = login(client).json()["access_token"]
    response = client.post("/api/auth/refresh", headers={**HEADERS, "Cookie": f"{sessions.COOKIE_NAME}=garbage"})
    assert response.status_code == 401 and "set-cookie" not in response.headers
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + access}).status_code == 200


def test_browser_eula_failed_accept_reload_and_version_change(client, app, monkeypatch):
    from fastapi import HTTPException
    from src.server.routes import license as license_routes
    class License:
        version = "synthetic-v1"
        accepted_version = None
        fail = True
        def is_eula_accepted(self, username):
            return self.accepted_version == self.version
        def get_current_eula(self):
            return {"version": self.version, "document_path": "synthetic-eula", "content": "Synthetic terms"}
        def accept_eula(self, **kwargs):
            assert kwargs["agreed"] is True
            if self.fail:
                raise HTTPException(503, detail="synthetic unavailable")
            self.accepted_version = self.version
            return self.get_current_eula()
    manager = License()
    app.state.license_manager = manager
    monkeypatch.setattr(license_routes, "get_license_manager", lambda request: manager)
    app.include_router(license_routes.compat_router)
    @app.get("/api/synthetic-business")
    async def business():
        return {"ok": True}
    access = login(client).json()["access_token"]
    headers = {"Authorization": "Bearer " + access}
    assert client.post("/api/license/eula/accept", headers=headers, json={"agreed": True}).status_code == 503
    assert client.get("/api/synthetic-business", headers=headers).json()["detail"]["code"] == "eula_acceptance_required"
    response = client.post("/api/auth/refresh", headers=HEADERS)
    assert response.status_code == 200
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    current = client.get("/api/license/eula/current", headers=headers)
    assert current.status_code == 200 and current.json()["accepted"] is False
    assert current.json()["accepted_version"] is None
    with client.websocket_connect(ORIGIN.replace("https", "wss") + "/ws/events", headers={"Origin": ORIGIN}) as ws:
        ws.send_json({"type": "auth", "token": response.json()["access_token"]})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4403
    manager.fail = False
    accepted = client.post("/api/license/eula/accept", headers=headers, json={"agreed": True})
    assert accepted.json()["accepted"] is True
    assert client.get("/api/synthetic-business", headers=headers).status_code == 200
    manager.version = "synthetic-v2"
    assert client.get("/api/synthetic-business", headers=headers).status_code == 403
    assert client.get("/api/license/eula/current", headers=headers).json()["accepted"] is False
    # Legacy bearer behavior is deliberately unchanged by the browser-only gate.
    legacy = create_access_token(LOGIN["username"], secret=app.state.settings.jwt_secret, expire_minutes=2)
    assert client.get("/api/synthetic-business", headers={"Authorization": "Bearer " + legacy}).status_code == 200


@pytest.mark.parametrize("prefix", ["", "/api"])
@pytest.mark.parametrize("submitted_version", [None, "synthetic-v2", "synthetic-v1"])
def test_browser_eula_accept_checks_displayed_version_before_saving(
    client, app, monkeypatch, prefix, submitted_version
):
    from src.server.routes import license as license_routes

    class License:
        version = "synthetic-v2"
        accepted_version = None
        accept_calls = 0

        def is_eula_accepted(self, username):
            return self.accepted_version == self.version

        def get_current_eula(self):
            return {"version": self.version, "content": "Updated synthetic terms"}

        def accept_eula(self, **kwargs):
            assert kwargs["agreed"] is True
            self.accept_calls += 1
            self.accepted_version = self.version
            return self.get_current_eula()

    manager = License()
    app.state.license_manager = manager
    monkeypatch.setattr(license_routes, "get_license_manager", lambda request: manager)
    app.include_router(license_routes.router)
    app.include_router(license_routes.compat_router)
    access = login(client).json()["access_token"]
    headers = {"Authorization": "Bearer " + access}
    payload = {"agreed": True}
    if submitted_version is not None:
        payload["version"] = submitted_version

    result = client.post(f"{prefix}/license/eula/accept", headers=headers, json=payload)

    assert result.headers["cache-control"] == "no-store"
    assert result.headers["pragma"] == "no-cache"
    if submitted_version == "synthetic-v1":
        assert result.status_code == 409
        assert result.json()["detail"]["code"] == "eula_version_changed"
        assert result.json()["detail"]["current_version"] == "synthetic-v2"
        assert manager.accept_calls == 0
        assert manager.accepted_version is None
        current = client.get(f"{prefix}/license/eula/current", headers=headers)
        assert current.status_code == 200
        assert current.json()["version"] == "synthetic-v2"
        assert current.json()["accepted"] is False
    else:
        assert result.status_code == 200
        assert result.json()["accepted"] is True
        assert result.json()["accepted_version"] == "synthetic-v2"
        assert manager.accept_calls == 1


def test_unknown_browser_audience_does_not_downgrade(app, settings):
    import base64
    import hmac
    import hashlib
    initial = sessions.get_session_store(app).create(settings)
    token, _ = sessions.create_browser_access(settings, initial)
    header, claims = sessions._claims(token)
    claims["aud"] = "ati-cloud-browser"
    body = sessions._segment(header) + "." + sessions._segment(claims)
    signature = sessions._encode(hmac.new(sessions._key(settings, "access"), body.encode(), hashlib.sha256).digest())
    with pytest.raises(InvalidTokenError):
        sessions.verify_trading_access(app, body + "." + signature, settings.jwt_secret)


@pytest.mark.parametrize("strip_api_prefix", [False, True])
def test_browser_session_through_tls_terminating_proxy(app, strip_api_prefix):
    """The public cookie URL survives the shipped Nginx /api rewrite."""
    app.state.settings = replace(app.state.settings, browser_auth_allowed_origins=(ORIGIN,))

    async def proxy(scope, receive, send):
        scope = dict(scope)
        if scope["type"] == "http":
            scope["scheme"] = "http"  # HTTPS terminates before the backend.
            if strip_api_prefix and scope["path"].startswith("/api/"):
                scope["path"] = scope["path"][4:]
                scope["raw_path"] = scope["path"].encode()
        await app(scope, receive, send)

    with TestClient(proxy, base_url=ORIGIN) as client:
        missing = client.post("/api/auth/refresh", headers=HEADERS)
        assert missing.status_code == 401
        assert missing.json()["detail"]["code"] == "refresh_invalid"
        signed_in = login(client)
        assert "Path=/api/auth" in signed_in.headers["set-cookie"]
        assert "Secure" in signed_in.headers["set-cookie"]
        for path in ("/api/auth/refresh", "/api/auth/logout"):
            for headers in ({"Origin": ORIGIN}, {**HEADERS, "Origin": "https://evil.test"}):
                rejected = client.post(path, headers=headers)
                assert rejected.status_code == 403
                assert rejected.json()["detail"]["code"] == "csrf_rejected"
                assert "set-cookie" not in rejected.headers
        refreshed = client.post("/api/auth/refresh", headers=HEADERS)
        assert refreshed.status_code == 200
        token = refreshed.json()["access_token"]
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        logged_out = client.post("/api/auth/logout", headers=HEADERS)
        assert logged_out.status_code == 204
        assert "Path=/api/auth" in logged_out.headers["set-cookie"]
        assert client.post("/api/auth/refresh", headers=HEADERS).status_code == 401
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_inactive_session_rechecks_under_write_lock_without_sqlite_upgrade(settings, monkeypatch):
    from threading import Event

    store = sessions.BrowserSessionStore(settings.browser_session_db_path)
    initial = store.create(settings)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE browser_session SET idle_expires=0 WHERE sid=?", (initial.sid,))
    reading_inactive = Event()
    active = store._active

    def observe(*args):
        result = active(*args)
        if not result:
            reading_inactive.set()
        return result

    monkeypatch.setattr(store, '_active', observe)
    with sqlite3.connect(store.path) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        result = pool.submit(store.validate, initial.sid, settings)
        assert reading_inactive.wait(2)
        writer.commit()
        with pytest.raises(sessions.RefreshInvalid):
            result.result(3)
        assert writer.execute("SELECT revoked FROM browser_session WHERE sid=?", (initial.sid,)).fetchone() == (1,)
