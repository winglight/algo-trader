import asyncio
import json
from datetime import datetime, timezone

import pytest

from risk_service.global_state import GlobalRiskCache, GlobalRiskRuntime, GlobalRiskSettings
from risk_service.config import RiskServiceSettings


class Redis:
    def __init__(self):
        self.values = {}
        self.expirations = {}
    async def get(self, key):
        await asyncio.sleep(0)
        return self.values.get(key)
    async def set(self, key, value, **kwargs):
        await asyncio.sleep(0)
        if kwargs.get("nx") and key in self.values:
            return False
        self.values[key] = value
        return True
    async def expire(self, key, seconds): self.expirations[key] = seconds
    async def mset(self, values): self.values.update(values)
    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)


class Manager:
    def __init__(self): self.client = Redis()
    async def get_client(self): return self.client


class Pubsub:
    async def publish(self, *args, **kwargs): pass


def snapshot(account, equity, logical="logical", adapter="ibkr_paper"):
    return {"adapter_id": adapter, "account": account, "broker_account_id": logical,
            "broker_account_identity_verified": True, "updated_at": "2026-10-19T12:00:00+00:00", "metrics": {"NetLiquidation": equity, "DailyPnL": 0}}


class Orders:
    async def list_orders(self, params):
        return {"items": [], "account_scope": {"schemaVersion": "account-order-history.v1",
            **{key: params[key] for key in ("adapter_id", "broker_account_id", "account_fingerprint")}}}

def runtime(manager=None):
    manager = manager or Manager()
    # Tests that exercise configured policy supply it explicitly. Runtime must
    # never manufacture the former 5% default for an unconfigured account.
    manager.client.values.setdefault("risk:broker_account:settings:logical", json.dumps({
        "max_drawdown_ratio": .05, "max_loss_streak_trades": 3,
        "consecutive_loss_days_threshold": 2, "halt_duration_days": 1,
        "single_trade_max_loss": None, "daily_max_loss": None, "weekend_force_close": False,
    }))
    return GlobalRiskRuntime(RiskServiceSettings(), manager, Pubsub(), Orders())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["verified", "legacy", "mismatch"])
async def test_real_sdk_receipt_reaches_risk_gate_without_losing_typed_identity(mode):
    import httpx
    from ati_shared_sdk.common.orders_api import OrderServiceClient

    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 10000))
    requests = []
    def handle(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        params = dict(request.url.params)
        requests.append(params)
        payload = {"items": [], "total": 0, "page": 1, "page_size": 50, "has_next": False}
        if mode != "legacy":
            payload["account_scope"] = {"schemaVersion": "account-order-history.v1",
                **{key: params[key] for key in ("adapter_id", "broker_account_id", "account_fingerprint")}}
            if mode == "mismatch":
                payload["account_scope"]["broker_account_id"] = "different"
        return httpx.Response(200, json=payload)
    client = OrderServiceClient("http://synthetic-orders", transport=httpx.MockTransport(handle), retry_attempts=0)
    try:
        r._orders_client = client
        await r._evaluate_loss_streak_trades()
        assert requests[0]["broker_account_id"] == "logical"
        assert "account" not in requests[0]
        assert not await r._cache.is_daily_halt()
        assert (await r._cache.identity_diagnostics())["tradeLossStreakEvidence"] == ("VERIFIED" if mode == "verified" else "UNVERIFIED")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_paper_live_paper_same_logical_binding_keeps_separate_peaks():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("paper", 100000))
    paper_scope = await r._cache.active_scope()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 11040))
    live_scope = await r._cache.active_scope()
    assert paper_scope != live_scope
    assert await r._cache.get_drawdown_ratio() == 0
    await r._evaluate_loss_streak_trades()
    assert not await r._cache.is_daily_halt()
    await r._update_drawdown_from_account_snapshot(snapshot("paper", 99000))
    assert await r._cache.active_scope() == paper_scope
    assert await r._cache.get_day_peak_equity() == 100000
    assert await r._cache.get_drawdown_ratio() == .01
    await r._update_drawdown_from_account_snapshot(snapshot("live", 11040))
    assert await r._cache.get_day_peak_equity() == 11040


@pytest.mark.asyncio
async def test_same_actual_account_restart_preserves_peak_ledger_and_halt():
    m = Manager()
    first = runtime(m)
    await first._update_drawdown_from_account_snapshot(snapshot("live", 10000))
    await first._update_drawdown_from_account_snapshot(snapshot("live", 9000))
    assert await first._cache.is_daily_halt()
    second = runtime(m)
    await second._update_drawdown_from_account_snapshot(snapshot("live", 9100))
    assert await second._cache.is_daily_halt()
    assert await second._cache.get_day_peak_equity() == 10000
    assert (await second._cache.load_daily_equity_ledger())["sample_count"] == 3


@pytest.mark.asyncio
async def test_unknown_binding_and_positions_only_identity_do_not_create_halt():
    c = GlobalRiskCache(Manager())
    await c.bind_broker_account("unknown")
    assert not await c.is_daily_halt()
    with pytest.raises(ValueError, match="unavailable"):
        await c.record_daily_equity(date_key="2026-10-19", equity=1,
              observed_at=datetime.now(timezone.utc), broker_daily_pnl=None)
    await c.bind_scope(adapter_id="ibkr_paper", account="live", broker_account_id="known")
    assert not await c.is_daily_halt()  # baseline readiness is diagnostic only
    assert (await c.identity_diagnostics())["equityBaselineReady"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["adapter_id", "account"])
async def test_missing_snapshot_identity_does_not_rebind_or_mutate(missing):
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    before = dict(r._cache._manager.client.values)
    value = snapshot("paper", 10000)
    value.pop(missing)
    await r._update_drawdown_from_account_snapshot(value)
    assert r._cache._manager.client.values == before


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 0])
async def test_invalid_equity_cannot_create_usable_baseline(value):
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", value))
    assert not await r._cache.is_daily_halt()
    assert await r._cache.load_daily_equity_ledger() is None


@pytest.mark.asyncio
async def test_legacy_equity_and_halt_are_preserved_without_inheriting_to_new_scope():
    m = Manager()
    legacy = {"risk:global:today:peak_equity:account:logical": "100000",
              "risk:global:halt:daily_active:account:logical": "1",
              "risk:global:halt:until:account:logical": "2099-10-20T04:00:00+00:00",
              "risk:account:daily_equity:account:logical:2026-10-19": '{"opening_equity":100000}'}
    m.client.values.update(legacy)
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot("live", 11040))
    assert await r._cache.get_day_peak_equity() == 11040
    assert await r._cache.get_drawdown_ratio() == 0
    assert not await r._cache.is_daily_halt()
    assert await r._cache.get_halt_until() is None
    await r._cache.set_daily_halt(False)
    await r._cache.set_halt_until(None)
    assert not await r._cache.is_daily_halt()
    assert (await r._cache.identity_diagnostics())["legacyIdentityUnverified"]
    for key, value in legacy.items():
        assert m.client.values[key] == value


@pytest.mark.asyncio
async def test_parallel_accounts_do_not_change_task_local_scope_between_awaits():
    r = runtime()
    async def update(account, values):
        for equity in values:
            await r._update_drawdown_from_account_snapshot(snapshot(account, equity))
        return await r._cache.active_scope(), await r._cache.get_day_peak_equity(), await r._cache.get_drawdown_ratio()
    a, b = await asyncio.gather(update("paper", [100000, 99000]), update("live", [10000, 9800]))
    assert a[0] != b[0]
    assert a[1:] == (100000, .01)
    assert b[1:] == (10000, .02)


@pytest.mark.asyncio
async def test_settings_still_resolve_logical_account_from_routing_hint():
    c = GlobalRiskCache(Manager())
    await c.save_settings(GlobalRiskSettings(.07, 4, 3, 2), broker_account_id="logical")
    await c.bind_scope(adapter_id="ibkr_paper", account="live", broker_account_id="logical")
    assert (await c.load_settings()).max_drawdown_ratio == .07
    await c.save_settings(GlobalRiskSettings(.09, 4, 3, 2))
    assert (await c.load_settings(broker_account_id="logical")).max_drawdown_ratio == .09


@pytest.mark.asyncio
async def test_read_only_broker_lookup_does_not_replace_active_account():
    m = Manager()
    c = GlobalRiskCache(m)
    await c.bind_scope(adapter_id="ib", account="a", broker_account_id="A")
    active = await c.bind_scope(adapter_id="ib", account="b", broker_account_id="B")
    reader = GlobalRiskCache(m)
    await reader.bind_broker_account("A")
    assert m.client.values["risk:global:active_scope"] == active


@pytest.mark.asyncio
async def test_identity_metadata_tamper_fails_closed_without_account_in_keys():
    c = GlobalRiskCache(Manager())
    scope = await c.bind_scope(adapter_id="ib", account="SYNTHETIC_PRIVATE_ACCOUNT", broker_account_id="A")
    assert "SYNTHETIC_PRIVATE_ACCOUNT" not in json.dumps(c._manager.client.values)
    key = "risk:global:scope_identity:" + scope
    value = json.loads(c._manager.client.values[key])
    value["adapter_id"] = "other"
    c._manager.client.values[key] = json.dumps(value)
    assert await c.scope_identity() is None
    assert not await c.is_daily_halt()


@pytest.mark.asyncio
async def test_unknown_adapter_diagnostics_does_not_invent_halt():
    r = runtime()
    result = await r.describe_halt_status("not-seen")
    assert not result["halt_active"] and not result["daily_halt"]
    assert result["halt_scope"] is None
    assert result["riskIdentity"]["verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [None, False, "true", "false", 1])
async def test_account_scope_ignores_legacy_verification_marker(marker):
    r = runtime()
    value = snapshot("live", 100)
    value["broker_account_identity_verified"] = marker
    await r._update_drawdown_from_account_snapshot(value)
    identity = await r._cache.scope_identity()
    assert identity["broker_account_id"] == "logical"
    assert identity["routing_broker_account_id"] == "logical"
    assert await r._cache.get_day_peak_equity() == 100
    assert not await r._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_verified_summary_field_is_supported_without_boolean_coercion():
    r = runtime()
    value = snapshot("live", 100)
    value.pop("broker_account_identity_verified")
    value["fields"] = {"BrokerAccountIdentityVerified": {"value": "true"}}
    await r._update_drawdown_from_account_snapshot(value)
    assert (await r._cache.scope_identity())["broker_account_id"] == "logical"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"items": []},
    {"items": [], "account_scope": {"schemaVersion": "account-order-history.v1"}},
    {"items": None},
])
async def test_old_orders_or_wrong_receipt_preserves_counter_and_blocks(response):
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    await r._cache.set_loss_streak_trades(3)
    await r._cache.set_daily_halt(True)
    class OldOrders:
        async def list_orders(self, params): return response
    r._orders_client = OldOrders()
    await r._evaluate_loss_streak_trades()
    assert await r._cache.get_loss_streak_trades() == 3
    assert await r._cache.is_daily_halt()
    assert (await r._cache.identity_diagnostics())["tradeLossStreakEvidence"] == "UNVERIFIED"


@pytest.mark.asyncio
async def test_verified_empty_order_history_is_zero_and_three_losses_still_halt():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    assert not await r._cache.is_daily_halt()  # history proof is not entry permission
    await r._evaluate_loss_streak_trades()
    assert await r._cache.get_loss_streak_trades() == 0
    assert not await r._cache.is_daily_halt()
    class LosingOrders(Orders):
        async def list_orders(self, params):
            result = await super().list_orders(params)
            result["items"] = [{"status": "Filled", "realized_pnl": pnl} for pnl in (-1, -2, -3, 2)]
            return result
    r._orders_client = LosingOrders()
    await r._evaluate_loss_streak_trades()
    assert await r._cache.get_loss_streak_trades() == 3
    assert await r._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_failed_orders_read_does_not_clear_existing_halt():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    await r._cache.set_loss_streak_trades(3)
    await r._cache.set_daily_halt(True)
    class UnavailableOrders:
        async def list_orders(self, params): raise RuntimeError("unavailable")
    r._orders_client = UnavailableOrders()
    await r._evaluate_loss_streak_trades()
    assert await r._cache.get_loss_streak_trades() == 3
    assert await r._cache.is_daily_halt()


@pytest.mark.asyncio
async def test_concurrent_status_read_cannot_relabel_snapshot_write():
    m = Manager()
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot("paper", 100000, logical="P"))
    await r._update_drawdown_from_account_snapshot(snapshot("live", 10000, logical="L"))
    await asyncio.gather(r._update_drawdown_from_account_snapshot(snapshot("paper", 99000, logical="P")),
                         r.describe_halt_status(broker_account_id="L"))
    await r._cache.bind_broker_account("P")
    assert await r._cache.get_drawdown_ratio() == .01
    await r._cache.bind_broker_account("L")
    assert await r._cache.get_drawdown_ratio() == 0


@pytest.mark.asyncio
async def test_reconnect_does_not_create_new_account_identity_or_clear_loss_streak():
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    scope = await r._cache.active_scope()
    await r._cache.set_loss_streak_trades(3)
    await r._cache.set_daily_halt(True)
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    assert await r._cache.active_scope() == scope
    assert await r._cache.get_loss_streak_trades() == 3
    assert await r._cache.is_daily_halt()


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledge", [False, True])
@pytest.mark.parametrize("path", ["clear", "acknowledge-legacy"])
async def test_official_clear_requires_explicit_legacy_ack_and_preserves_current_risk(acknowledge, path):
    import httpx
    from fastapi import FastAPI
    from src.risk_service.routes.global_settings import router

    m = Manager()
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    await r._evaluate_loss_streak_trades()
    await r._cache.set_daily_halt(True)
    scope = await r._cache.active_scope()
    legacy = {
        "risk:global:halt:daily_active:account:logical": "1",
        "risk:global:halt:until:account:logical": "invalid-legacy-time",
        "risk:global:halt:snapshot:account:logical": "preserved-audit",
        "risk:global:today:peak_equity:account:logical": "100000",
        "risk:account:daily_equity:account:logical:2026-10-19": "preserved-ledger",
        "risk:global:halt:daily_active:account:other": "1",
    }
    m.client.values.update(legacy)
    before = dict(m.client.values)
    import fakeredis.aioredis
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.mset(m.client.values)
    m.client = redis
    app = FastAPI()
    app.state.redis_manager = m
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic-risk") as client:
        response = await client.post(f"/risk/global-halt/{path}", params={
            "broker_account_id": "logical",
            "acknowledge_legacy_identity_unverified": str(acknowledge).lower(),
            "expected_scope_hash": scope,
        })
    keys = await redis.keys('*')
    values = dict(zip(keys, await redis.mget(keys)))
    if path == "acknowledge-legacy" and not acknowledge:
        assert response.status_code == 409
        assert values == before
        return
    assert response.status_code == 200
    result = response.json()
    if not acknowledge:
        # The existing clear action clears only its explicit current target.
        assert result["cleared"] is True
        assert not await r._cache.is_daily_halt()
        for key, value in legacy.items():
            assert values[key] == value
    else:
        assert result["cleared"] is False
        assert await r._cache.is_daily_halt()
        assert values[f"risk:global:halt:daily_active:{scope}"] == "1"
        assert result["legacyCleared"] is True and result["currentAccountRiskStillApplies"] is True
        assert "risk:global:halt:daily_active:account:logical" not in values
        assert "risk:global:halt:until:account:logical" not in values
        for key, value in legacy.items():
            if key not in {"risk:global:halt:daily_active:account:logical", "risk:global:halt:until:account:logical"}:
                assert values[key] == value
        records = [value for key, value in values.items()
                   if key.startswith(f"risk:global:legacy_halt_acknowledgement:{scope}:")]
        assert len(records) == 1
        record = json.loads(records[0])
        assert record["legacyDailyPresent"] and record["legacyUntilPresent"]
        assert record["scopeHash"] == scope and "live" not in json.dumps(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledge", [False, True])
async def test_unverified_legacy_target_can_be_cleared_without_identity_business_gate(acknowledge):
    import httpx
    from fastapi import FastAPI
    from src.risk_service.routes.global_settings import router

    m = Manager()
    m.client.values["risk:global:halt:daily_active:account:unknown"] = "1"
    import fakeredis.aioredis
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await redis.mset(m.client.values)
    m.client = redis
    app = FastAPI()
    app.state.redis_manager = m
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic-risk") as client:
        response = await client.post("/risk/global-halt/clear", params={
            "broker_account_id": "unknown", "acknowledge_legacy_identity_unverified": str(acknowledge).lower(),
            "expected_scope_hash": "account:unknown",
        })
    keys = await redis.keys('*')
    values = dict(zip(keys, await redis.mget(keys)))
    assert response.status_code == 200
    assert "risk:global:halt:daily_active:account:unknown" not in values
    assert response.json()["riskIdentity"]["verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", [None, "v2:stale-or-other-account"])
@pytest.mark.parametrize("path", ["clear", "acknowledge-legacy"])
async def test_legacy_acknowledgement_requires_same_diagnosed_scope(expected, path):
    import httpx
    from fastapi import FastAPI
    from src.risk_service.routes.global_settings import router

    m = Manager()
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    m.client.values["risk:global:halt:daily_active:account:logical"] = "1"
    before = dict(m.client.values)
    app = FastAPI()
    app.state.redis_manager = m
    app.include_router(router)
    params = {"broker_account_id": "logical", "acknowledge_legacy_identity_unverified": "true"}
    if expected is not None:
        params["expected_scope_hash"] = expected
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic-risk") as client:
        response = await client.post(f"/risk/global-halt/{path}", params=params)
    assert response.status_code == 409
    assert m.client.values == before


@pytest.mark.asyncio
async def test_switch_after_confirmation_cannot_clear_new_account_state():
    import httpx
    from fastapi import FastAPI
    from src.risk_service.routes.global_settings import router

    m = Manager()
    r = runtime(m)
    await r._update_drawdown_from_account_snapshot(snapshot("old", 100, logical="old-logical"))
    old_scope = await r._cache.active_scope()
    m.client.values["risk:global:halt:daily_active:account:old-logical"] = "1"
    m.client.values["risk:global:halt:daily_active:account:new-logical"] = "1"
    original_set = m.client.set
    switched = []
    async def set_and_switch(key, value, **kwargs):
        await original_set(key, value, **kwargs)
        if key.startswith("risk:global:legacy_halt_acknowledgement:"):
            async def switch_account():
                await r._update_drawdown_from_account_snapshot(snapshot("new", 100, logical="new-logical"))
                await r._cache.set_daily_halt(True)
                return await r._cache.active_scope()
            switched.append(await asyncio.create_task(switch_account()))
    m.client.set = set_and_switch
    app = FastAPI()
    app.state.redis_manager = m
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic-risk") as client:
        response = await client.post("/risk/global-halt/clear", params={
            "broker_account_id": "old-logical", "acknowledge_legacy_identity_unverified": "true",
            "expected_scope_hash": old_scope,
        })
    assert response.status_code == 200 and response.json()["legacyCleared"] is True
    assert "risk:global:halt:daily_active:account:old-logical" not in m.client.values
    assert m.client.values["risk:global:halt:daily_active:account:new-logical"] == "1"
    assert m.client.values[f"risk:global:halt:daily_active:{switched[0]}"] == "1"
    assert m.client.values["risk:global:active_scope"] == switched[0] != old_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["legacy", "current"])
@pytest.mark.parametrize("kind", ["until", "daily_active"])
@pytest.mark.parametrize("value", ["malformed", b"\xff"])
async def test_malformed_halt_state_does_not_add_new_business_hold_or_rewrite(namespace, kind, value):
    r = runtime()
    await r._update_drawdown_from_account_snapshot(snapshot("live", 100))
    await r._evaluate_loss_streak_trades()
    scope = "account:logical" if namespace == "legacy" else await r._cache.active_scope()
    key = f"risk:global:halt:{kind}:{scope}"
    r._cache._manager.client.values[key] = value
    result = await r.describe_halt_status(broker_account_id="logical")
    assert not result["halt_active"] and not result["daily_halt"]
    assert r._cache._manager.client.values[key] == value


@pytest.mark.asyncio
async def test_legacy_ack_route_fails_closed_on_old_backend_without_calling_clear():
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    clears = []
    @app.post("/risk/global-halt/clear")
    async def old_clear():
        clears.append(True)
        return {"cleared": True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://old-risk") as client:
        response = await client.post("/risk/global-halt/acknowledge-legacy", params={
            "broker_account_id": "logical", "acknowledge_legacy_identity_unverified": "true",
            "expected_scope_hash": "v2:synthetic",
        })
    assert response.status_code == 404
    assert not clears


