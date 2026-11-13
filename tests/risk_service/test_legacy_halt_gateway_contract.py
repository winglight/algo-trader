"""Gateway -> real SDK HTTP client/models -> real Risk ASGI route contract."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import fakeredis.aioredis
from fastapi import FastAPI, HTTPException

from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from ati_shared_sdk.common.risk_api import RiskServiceClient
from src.risk_service.routes.global_settings import router as risk_router
from src.server.routes import risk as gateway
from src.server.routes import broker_runtime
from test_account_identity_scope import Manager, runtime, snapshot


async def redis_values(manager):
    # Transport notifications are not account financial state. Their async
    # delivery may add a stream between this read and a reset assertion.
    keys = [key for key in await manager.client.keys('*') if key != 'ati:runtime:changes']
    return dict(zip(keys, await manager.client.mget(keys))) if keys else {}


async def build_roundtrip(monkeypatch, *, old_risk=False, authenticated=True):
    manager = Manager()
    engine = runtime(manager)
    await engine._update_drawdown_from_account_snapshot(snapshot("synthetic-live", 100))
    await engine._evaluate_loss_streak_trades()
    await engine._cache.set_daily_halt(True)
    scope = await engine._cache.active_scope()
    legacy_key = "risk:global:halt:daily_active:account:logical"
    manager.client.values[legacy_key] = "1"
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.mset(manager.client.values)
    manager.client = redis
    upstream_calls = []
    risk = FastAPI()
    risk.state.redis_manager = manager
    @risk.middleware("http")
    async def record(request, call_next):
        upstream_calls.append((request.method, request.url.path))
        return await call_next(request)
    @risk.get("/healthz")
    async def health(): return {"status": "ok"}
    if old_risk:
        @risk.post("/risk/global-halt/clear")
        async def old_clear():
            await manager.client.delete(legacy_key)
            return {"cleared": True}
    else:
        risk.include_router(risk_router)
    client = RiskServiceClient("http://synthetic-risk", transport=httpx.ASGITransport(app=risk), retry_attempts=0)
    app = FastAPI()
    app.state.risk_client = client
    async def profiles(): return {"profiles": [{"current_broker_account_id": "logical"}]}
    monkeypatch.setattr(broker_runtime, "_orchestrator", lambda request: SimpleNamespace(profiles=profiles))
    # Account authorization now reads the native account identity catalog.
    # Keep this roundtrip's profile fixture authoritative for that read too.
    from src.server.routes import broker_accounts
    from urllib.parse import unquote
    async def catalog(request, method, path):
        account = unquote(path.split('/')[-2])
        for profile in (await broker_runtime._orchestrator(request).profiles())['profiles']:
            allowed = {profile.get('current_broker_account_id'),
                       *(item['id'] for item in profile.get('accounts', []))}
            if account in allowed:
                return 200, {'broker_account_id': account, 'profile_id': 'synthetic-profile'}, {}
        raise HTTPException(status_code=404)
    monkeypatch.setattr(broker_accounts, '_proxy', catalog)
    monkeypatch.setattr(gateway, "require_service_license", lambda *args, **kwargs: None)
    async def user():
        if not authenticated:
            raise HTTPException(status_code=401)
        now = datetime.now(timezone.utc)
        return AuthenticatedUser("synthetic-user", (), now, now + timedelta(hours=1))
    app.dependency_overrides[get_current_user] = user
    app.include_router(gateway.router)
    return app, client, manager, engine, scope, upstream_calls


@pytest.mark.asyncio
async def test_gateway_models_preserve_identity_ack_and_current_halt(monkeypatch):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        diagnostics = await client.get("/risk/global-halt/diagnostics", params={"broker_account_id": "logical"})
        assert diagnostics.status_code == 200, diagnostics.text
        identity = diagnostics.json()["riskIdentity"]
        assert identity == {"schemaVersion": "account-risk-identity.v2", "verified": True,
            "equityBaselineReady": True, "scopeHash": scope, "legacyIdentityUnverified": True,
            "tradeLossStreakEvidence": "VERIFIED"}
        normal = await client.post("/risk/global-halt/clear", params={"broker_account_id": "logical"})
        assert normal.json()["cleared"] is True
        assert normal.json()["riskIdentity"] == identity
        await engine._cache.set_daily_halt(True)
        response = await client.post("/risk/global-halt/acknowledge-legacy", params={
            "broker_account_id": "logical", "acknowledge_legacy_identity_unverified": "true", "expected_scope_hash": scope})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["legacyCleared"] is True and result["cleared"] is False
        assert result["currentAccountRiskStillApplies"] is True
        assert result["riskIdentity"]["scopeHash"] == scope
        assert result["riskIdentity"]["legacyIdentityUnverified"] is False
        current = await client.get("/risk/global-status", params={"broker_account_id": "logical"})
        assert current.status_code == 200 and current.json()["daily_halt"] is True
        assert current.json()["riskIdentity"] == result["riskIdentity"]
    assert await manager.client.get(f"risk:global:halt:daily_active:{scope}") == "1"
    assert not await manager.client.exists("risk:global:halt:daily_active:account:logical")
    await sdk.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [("old", 404), ("stale", 409), ("unconfirmed", 409), ("other-account", 404), ("unauthenticated", 401)])
async def test_gateway_ack_preserves_failures_without_fallback_or_state_changes(monkeypatch, case, expected):
    app, sdk, manager, engine, scope, calls = await build_roundtrip(monkeypatch, old_risk=case == "old", authenticated=case != "unauthenticated")
    before = await redis_values(manager)
    params = {"broker_account_id": "other" if case == "other-account" else "logical",
        "acknowledge_legacy_identity_unverified": "false" if case == "unconfirmed" else "true",
        "expected_scope_hash": "v2:stale" if case == "stale" else scope}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        response = await client.post("/risk/global-halt/acknowledge-legacy", params=params)
    assert response.status_code == expected, response.text
    assert await redis_values(manager) == before
    assert ("POST", "/risk/global-halt/clear") not in calls
    assert sum(method == "POST" for method, _ in calls) == (1 if case in {"old", "stale"} else 0)
    await sdk.aclose()
