import asyncio
from dataclasses import FrozenInstanceError
from dataclasses import replace

import fakeredis.aioredis
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.risk.config import load_risk_settings
from ati_shared_sdk.common.risk.engine import PositionRiskContext, RiskEngine, RiskPositionExecutionPolicy
from ati_shared_sdk.common.risk.models import PositionLimit, RiskActionType, RiskRule
from src.risk_service.account_execution_settings import (
    BASELINE_REVISION_KEY, KEYSPACE_MARKER,
    AccountExecutionSettingsStore,
    ExecutionSettingsConflict,
    ExecutionSettingsError,
    ExecutionSettingsUpdate,
    ExecutionValues,
    RiskExecutionBaseline,
    execution_settings_key,
)


def baseline(**values):
    return RiskExecutionBaseline(
        keyspace_marker="a" * 32,
        settings=ExecutionValues(
            trailing_cooldown_seconds=values.get("trailing", 11),
            exit_cooldown_seconds=values.get("exit", 7),
            default_reduce_fraction=values.get("reduce", 0.2),
        ),
    )


def update(version=0, expected_baseline_revision=None, **settings):
    return ExecutionSettingsUpdate.model_validate({
        "expected_version": version,
        "expected_baseline_revision": (expected_baseline_revision or baseline().revision) if version == 0 else None,
        "settings": {
            "trailing_cooldown_seconds": 8, "exit_cooldown_seconds": 4,
            "default_reduce_fraction": 0.5, **settings,
        },
    })


async def seed_store(redis, source=None):
    source = source or baseline()
    await redis.mset({KEYSPACE_MARKER: source.keyspace_marker, BASELINE_REVISION_KEY: source.revision})


def test_first_view_is_exact_legacy_without_seed_and_account_save_is_isolated():
    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        store = AccountExecutionSettingsStore(redis)
        legacy = baseline()
        await seed_store(redis, legacy)
        # Reuse the current native parsing (including a custom deployment configuration).
        settings = load_risk_settings({
            "RISK_TRAILING_COOLDOWN": "11", "RISK_EXIT_COOLDOWN": "7", "RISK_DEFAULT_REDUCE_FRACTION": ".2",
        })
        assert ExecutionValues.from_engine(settings) == legacy.settings
        before = await store.read_view("paper-A", legacy)
        assert before.resource_version == 0 and before.source == "LEGACY_ENV" and before.settings == legacy.settings
        assert not await redis.exists(execution_settings_key("paper-A"))
        after = await store.save("paper-A", update(), legacy)
        assert after.resource_version == 1 and after.source == "ACCOUNT"
        assert await AccountExecutionSettingsStore(redis).read_view("paper-A", legacy) == after
        assert (await store.read_view("paper-B", legacy)).settings == legacy.settings
        next_legacy = baseline(reduce=0.9)
        await seed_store(redis, next_legacy)
        assert (await store.read_view("paper-A", next_legacy)).settings == after.settings
        await redis.aclose()
    asyncio.run(run())


def test_concurrent_compare_and_set_has_only_one_winner():
    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        store = AccountExecutionSettingsStore(redis)
        legacy = baseline()
        await seed_store(redis, legacy)
        results = await asyncio.gather(
            store.save("paper-A", update(default_reduce_fraction=0.2), legacy),
            store.save("paper-A", update(default_reduce_fraction=0.3), legacy),
            return_exceptions=True,
        )
        assert sum(isinstance(result, ExecutionSettingsConflict) for result in results) == 1
        saved = await store.read_view("paper-A", legacy)
        assert saved.resource_version == 1
        assert (await store.save("paper-A", update(1, default_reduce_fraction=saved.settings.default_reduce_fraction), legacy)).resource_version == 2
        await redis.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("values", [
    {"trailing_cooldown_seconds": -1}, {"exit_cooldown_seconds": 86401},
    {"exit_cooldown_seconds": True}, {"default_reduce_fraction": 0},
    {"default_reduce_fraction": 1.01}, {"default_reduce_fraction": float("nan")},
    {"enabled": False},
])
def test_invalid_input_refused(values):
    with pytest.raises(ValidationError):
        update(**values)


def test_unknown_keyspace_and_invalid_record_cannot_fall_back_or_write_over_them():
    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        store = AccountExecutionSettingsStore(redis)
        legacy = baseline()
        with pytest.raises(ExecutionSettingsError, match="STORE_UNAVAILABLE"):
            await store.save("A", update(), legacy)
        await seed_store(redis, legacy)
        key = execution_settings_key("A")
        await redis.set(key, '{"resource_version":1,"raw_never_echo":true}')
        with pytest.raises(ExecutionSettingsError, match="SETTINGS_INVALID"):
            await store.read_view("A", legacy)
        with pytest.raises(ExecutionSettingsError, match="SETTINGS_INVALID"):
            await store.save("A", update(1), legacy)
        assert await redis.get(key) == b'{"resource_version":1,"raw_never_echo":true}'
        await redis.aclose()
    asyncio.run(run())


def test_engine_reduction_policy_is_immutable_and_not_shared_across_accounts():
    engine = RiskEngine(load_risk_settings({"RISK_DEFAULT_REDUCE_FRACTION": ".2"}))
    engine.upsert_rule(RiskRule(id="r", symbol="MNQ", position_limit=PositionLimit(max_long=2)))
    base = PositionRiskContext(symbol="MNQ", quantity=6, avg_cost=100, market_price=100)
    a = RiskPositionExecutionPolicy(11, 7, 0.5)
    b = RiskPositionExecutionPolicy(6, 4, 0.75)
    with pytest.raises(FrozenInstanceError):
        a.default_reduce_fraction = 0.7

    def evaluated(ctx):
        return [action.quantity for event in engine.evaluate_position(ctx) for action in event.actions
                if action.action == RiskActionType.REDUCE_POSITION]

    assert evaluated(replace(base, execution_scope="scope-a", execution_identity=("scope-a", "instrument", "life-a"), execution_policy=a)) == [2]
    assert evaluated(replace(base, execution_scope="scope-b", execution_identity=("scope-b", "instrument", "life-b"), execution_policy=b)) == [3]
    assert evaluated(base) == [0.8]
    assert len(engine._account_state) == 2
    engine.remove_rule("r")
    assert not engine._account_state


def test_verified_native_account_scope_rejects_reused_adapter_labels_and_wrong_account():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.risk_service.global_state import GlobalRiskCache

    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
        publisher = GlobalRiskCache(manager)
        paper_a = await publisher.bind_scope(adapter_id="sim", account="SYNTH-A", broker_account_id="paper-A")
        reader = GlobalRiskCache(manager)
        assert await reader.verified_position_execution_account("SYNTH-A") == ("paper-A", paper_a)
        assert await reader.verified_position_execution_account("SYNTH-B") is None
        assert await reader.verified_position_execution_account("") is None
        # Same native label can be used by several logical simulator accounts.
        await publisher.bind_scope(adapter_id="sim", account="SYNTH-A", broker_account_id="paper-B")
        assert await reader.verified_position_execution_account("SYNTH-A") is None
        paper_c = await publisher.bind_scope(adapter_id="ibkr_paper", account="SYNTH-C", broker_account_id="paper-C")
        assert await reader.verified_position_execution_account("SYNTH-A") is None
        assert await reader.verified_position_execution_account("SYNTH-C") == ("paper-C", paper_c)
        await redis.aclose()
    asyncio.run(run())


def test_native_baseline_route_exposes_only_effective_values_and_requires_keyspace():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from src.risk_service.routes.global_settings import account_execution_baseline

    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        engine = RiskEngine(load_risk_settings({
            "RISK_TRAILING_COOLDOWN": "11", "RISK_EXIT_COOLDOWN": "7", "RISK_DEFAULT_REDUCE_FRACTION": ".2",
        }))
        state = SimpleNamespace(
            redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=redis)),
            risk_service=SimpleNamespace(engine=engine),
        )
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        with pytest.raises(HTTPException) as unavailable:
            await account_execution_baseline(request)
        assert unavailable.value.status_code == 503
        assert not await redis.exists(KEYSPACE_MARKER), "read-only route must not initialize a store"
        await seed_store(redis)
        assert (await account_execution_baseline(request)).model_dump() == baseline().model_dump()
        await redis.aclose()
    asyncio.run(run())


def test_cooldown_timestamps_are_per_account_and_legacy_evaluation_is_unchanged(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from ati_shared_sdk.common.risk import engine as engine_module

    now = datetime(2026, 11, 23, 14, tzinfo=timezone.utc)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return now

    monkeypatch.setattr(engine_module, "datetime", FrozenClock)
    engine = RiskEngine(load_risk_settings({"RISK_EXIT_COOLDOWN": "7"}))
    engine.upsert_rule(RiskRule(id="fixed", symbol="MNQ", stop_loss_price=99))
    base = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=98)
    assert engine.evaluate_position(replace(base, execution_scope="scope-a", execution_identity=("scope-a", "instrument", "life-a"),
        execution_policy=RiskPositionExecutionPolicy(11, 3, 0.5)))
    assert engine._account_state[(("scope-a", "instrument", "life-a"), "fixed")].exit_cooldown_until == now + timedelta(seconds=3)
    assert engine.evaluate_position(replace(base, execution_scope="scope-b", execution_identity=("scope-b", "instrument", "life-b"),
        execution_policy=RiskPositionExecutionPolicy(6, 9, 0.75)))
    assert engine._account_state[(("scope-b", "instrument", "life-b"), "fixed")].exit_cooldown_until == now + timedelta(seconds=9)
    assert engine.evaluate_position(base)
    assert engine._state["fixed"].exit_cooldown_until == now + timedelta(seconds=7)


def test_trailing_cooldown_comes_from_scoped_runtime_policy(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from ati_shared_sdk.common.risk import engine as engine_module

    now = datetime(2026, 11, 23, 14, tzinfo=timezone.utc)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return now

    monkeypatch.setattr(engine_module, "datetime", FrozenClock)
    engine = RiskEngine(load_risk_settings({"RISK_TRAILING_COOLDOWN": "7"}))
    engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
    base = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3)
    alpha = replace(base, execution_scope="scope-a", execution_identity=("scope-a", "instrument", "life-a"), execution_policy=RiskPositionExecutionPolicy(11, 3, 0.5))
    beta = replace(base, execution_scope="scope-b", execution_identity=("scope-b", "instrument", "life-b"), execution_policy=RiskPositionExecutionPolicy(16, 9, 0.75))
    for ctx, secs in ((alpha, 11), (beta, 16), (base, 7)):
        engine.evaluate_position(ctx)
        events = engine.evaluate_position(replace(ctx, market_price=101))
        assert events
        runtime_state = (engine._account_state[(ctx.execution_identity, "atr")] if ctx.execution_scope else engine._state["atr"])
        assert runtime_state.cooldown_until == now + timedelta(seconds=secs)


def test_gateway_enforces_admin_account_catalog_and_cas_on_real_http_routes(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import httpx
    from fastapi import FastAPI, HTTPException
    from src.server.routes import risk as gateway

    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        await seed_store(redis)
        app = FastAPI()
        app.include_router(gateway.router)
        app.state.redis_client = redis
        native = AsyncMock(return_value=baseline().model_dump(mode="json"))
        app.state.risk_client = SimpleNamespace(get_account_execution_baseline=native)
        role = SimpleNamespace(roles=["member"])
        app.dependency_overrides[gateway.get_current_user] = lambda: role
        async def catalog(_request, account):
            if account not in {"paper-A", "paper-B"}:
                raise HTTPException(404, detail="broker_account_not_found")
            return account
        verify_account = AsyncMock(side_effect=catalog)
        monkeypatch.setattr(gateway, "_require_broker_account", verify_account)
        monkeypatch.setattr(gateway, "require_service_license", lambda *args, **kwargs: None)
        route = "/risk/account-execution-settings"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            url = route + "?broker_account_id=paper-A"
            assert (await client.get(url)).status_code == 403
            assert (await client.put(url, json=update().model_dump())).status_code == 403
            verify_account.assert_not_awaited()
            native.assert_not_awaited()
            role.roles = ["admin"]
            assert (await client.get(route + "?broker_account_id=unconfigured")).status_code == 404
            native.assert_not_awaited()
            legacy = await client.get(url)
            assert legacy.status_code == 200
            assert legacy.json()["source"] == "LEGACY_ENV"
            assert legacy.json()["settings"] == baseline().settings.model_dump()
            saved = await client.put(url, json=update().model_dump())
            assert saved.status_code == 200
            assert saved.json()["source"] == "ACCOUNT"
            assert saved.json()["resource_version"] == 1
            assert (await client.get(url)).json() == saved.json()
            conflict = await client.put(url, json=update().model_dump())
            assert conflict.status_code == 409 and conflict.json()["detail"] == "VERSION_CONFLICT"
            other = await client.get(route + "?broker_account_id=paper-B")
            assert other.json()["resource_version"] == 0
            assert (await client.put(url, json={"expected_version": 1, "settings": {}})).status_code == 422
            native.return_value = {**baseline().model_dump(mode="json"), "keyspace_marker": "b" * 32}
            assert (await client.get(url)).status_code == 503
            assert (await client.put(url, json=update(1).model_dump())).status_code == 503
        assert (await AccountExecutionSettingsStore(redis).read_view("paper-A", baseline())).resource_version == 1
        await redis.aclose()
    asyncio.run(run())


def test_runtime_prefetch_isolates_policy_and_expires_proof_without_resetting_stop(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from redis.exceptions import ConnectionError
    from src.risk_service.config import RiskServiceSettings
    from src.risk_service.global_state import GlobalRiskCache
    from src.risk_service import service as risk_module

    now = [100.0]
    monkeypatch.setattr(risk_module, "monotonic", lambda: now[0])

    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
        publisher = GlobalRiskCache(manager)
        await seed_store(redis)
        scope_a = await publisher.bind_scope(adapter_id="ibkr_paper", account="SYNTH-A", broker_account_id="paper-A")
        engine = RiskEngine(load_risk_settings({"RISK_EXIT_COOLDOWN": "7"}))
        engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
        engine.upsert_rule(RiskRule(id="r", symbol="MNQ", rule_type="strategy_exit"))
        engine.upsert_rule(RiskRule(id="local", symbol="MNQ", rule_type="strategy_exit",
                                    notes='exit_config: {"exit_cooldown_seconds": 6}'))
        risk = risk_module.RiskService(RiskServiceSettings(), engine=engine, redis_manager=manager)
        base = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                                   account="SYNTH-A", contract_id=1, position_lifecycle_id="first")

        assert risk._position_execution_context(base).execution_scope is None
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        before = risk._position_execution_context(base)
        assert before.execution_scope == scope_a and before.execution_policy is None
        assert await risk._resolve_rule_exit_cooldown_seconds(rule_id="r", symbol="MNQ") == 7
        store = AccountExecutionSettingsStore(redis)
        await store.save("paper-A", update(), baseline())
        now[0] += 3
        assert risk._position_execution_context(base).execution_policy is None
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        current = risk._position_execution_context(base)
        assert current.execution_policy == RiskPositionExecutionPolicy(8, 4, .5)
        assert current.execution_identity == (scope_a, "conid:1", "first")
        assert engine.evaluate_position(current) == ()
        assert engine.snapshot_rule_state("atr", execution_identity=current.execution_identity)["trailing_stop_price"] == 104
        # Dispatcher uses its established legacy fallback, not this optional cache.
        assert await risk._resolve_rule_exit_cooldown_seconds(rule_id="r", symbol="MNQ") == 7
        assert await risk._resolve_rule_exit_cooldown_seconds(rule_id="local", symbol="MNQ") == 6
        manager.get_client.side_effect = ConnectionError("fixture unavailable")
        now[0] += 3
        retained = risk._position_execution_context(base)
        assert retained.execution_identity == current.execution_identity
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        now[0] += 3
        expired = risk._position_execution_context(replace(base, market_price=103))
        assert expired.execution_scope is None and expired.execution_policy is None
        assert expired.execution_native_identity == current.execution_native_identity
        assert any(action.action == RiskActionType.CLOSE_POSITION
                   for event in engine.evaluate_position(expired) for action in event.actions)
        assert engine.snapshot_rule_state("atr", execution_identity=current.execution_identity)["trailing_stop_price"] == 104
        for changed in (replace(base, contract_id=2), replace(base, position_lifecycle_id="next"), replace(base, account="SYNTH-C")):
            assert risk._position_execution_context(changed, schedule_refresh=False).execution_policy is None
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        manager.get_client.side_effect = None
        await publisher.bind_scope(adapter_id="ibkr_paper", account="SYNTH-B", broker_account_id="paper-B")
        now[0] += 3
        risk._position_execution_context(base)
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        switched = risk._position_execution_context(base)
        assert switched.execution_policy is None and switched.execution_scope is None
        await redis.aclose()

    asyncio.run(run())


def test_prefetch_reads_only_and_ignores_position_signature_heuristics(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import datetime, timezone
    from src.risk_service.config import RiskServiceSettings
    from src.risk_service.global_state import GlobalRiskCache
    from src.risk_service import service as risk_module

    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
        await seed_store(redis)
        await GlobalRiskCache(manager).bind_scope(adapter_id="ibkr_paper", account="SYNTH-A", broker_account_id="paper-A")
        await AccountExecutionSettingsStore(redis).save("paper-A", update(), baseline())
        run_command = redis.execute_command
        commands = []

        async def read_only(command, *args, **kwargs):
            assert command in {"GET", "MGET"}
            commands.append(command)
            return await run_command(command, *args, **kwargs)

        monkeypatch.setattr(redis, "execute_command", read_only)
        risk = risk_module.RiskService(RiskServiceSettings(), redis_manager=manager)
        partial = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110,
                                       account="SYNTH-A", contract_id=1)
        # Even a cached cost/size match does not attest this native lifecycle.
        risk._spec_position_cache[risk._spec_position_cache_key("MNQ", "SYNTH-A")] = SimpleNamespace(
            opened_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            refreshed_at=datetime.now(timezone.utc),
            position_signature=risk._spec_position_signature(
                risk_module.PositionState(symbol="MNQ", quantity=2, avg_cost=100,
                                          account="SYNTH-A", contract_id=1)),
        )
        assert risk._position_execution_context(partial).execution_native_identity is None
        assert not risk._position_execution_prefetch
        exact = replace(partial, position_lifecycle_id="exact")
        assert risk._position_execution_context(exact, schedule_refresh=False).execution_policy is None
        assert not risk._position_execution_prefetch
        assert risk._position_execution_context(exact).execution_policy is None
        await asyncio.gather(*tuple(risk._position_execution_prefetch.values()))
        assert risk._position_execution_context(exact).execution_policy == RiskPositionExecutionPolicy(8, 4, .5)
        assert "MGET" in commands
        await redis.aclose()

    asyncio.run(run())


def test_hanging_optional_redis_does_not_delay_real_position_evaluation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from src.risk_service.config import RiskServiceSettings
    from src.risk_service import service as risk_module

    monkeypatch.setattr(risk_module, "_EXECUTION_PREFETCH_TIMEOUT_SECONDS", .2)

    async def run():
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def hanging_read():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        redis_manager = SimpleNamespace(get_client=AsyncMock(side_effect=hanging_read))
        engine = RiskEngine()
        engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
        risk = risk_module.RiskService(RiskServiceSettings(), engine=engine, redis_manager=redis_manager)
        risk._position_evaluation_session = AsyncMock(return_value="RTH")
        risk._evaluate_spec_exit_decision = AsyncMock(return_value=(None, None, None))
        risk._shadowed_strategy_exit_rule_ids = Mock(return_value=())
        risk._deliver_position_events = AsyncMock(side_effect=lambda context, events, **kw: events)
        base = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                                   account="SYNTH-A", contract_id=1, position_lifecycle_id="first")
        assert await risk.evaluate_position(base, _spec_prepared=True) == ()
        await asyncio.wait_for(entered.wait(), .1)
        pending = next(iter(risk._position_execution_prefetch.values()))
        assert not pending.done()

        events = await asyncio.wait_for(
            risk.evaluate_position(replace(base, market_price=103), _spec_prepared=True), timeout=.05,
        )
        assert any(action.action == RiskActionType.CLOSE_POSITION for event in events for action in event.actions)
        assert engine.snapshot_rule_state("atr")["trailing_stop_price"] == 104
        risk._deliver_position_events.assert_awaited_once()
        assert not pending.done() and not cancelled.is_set()
        redis_manager.get_client.assert_awaited_once()  # At most one optional task per lifecycle.
        await asyncio.wait_for(pending, timeout=.5)
        assert cancelled.is_set()
        assert not risk._position_execution_prefetch

    asyncio.run(run())


def test_first_save_rejects_stale_legacy_baseline_revision():
    async def run():
        redis = fakeredis.aioredis.FakeRedis()
        store = AccountExecutionSettingsStore(redis)
        await seed_store(redis)
        first_view = await store.read_view("paper-A", baseline())
        restarted = baseline(trailing=19)
        await seed_store(redis, restarted)
        with pytest.raises(ExecutionSettingsConflict, match="VERSION_CONFLICT"):
            await store.save("paper-A", update(expected_baseline_revision=first_view.baseline_revision), restarted)
        with pytest.raises(ExecutionSettingsConflict, match="VERSION_CONFLICT"):
            await store.save("paper-A", update(expected_baseline_revision=first_view.baseline_revision), baseline())
        assert not await redis.exists(execution_settings_key("paper-A"))
        assert (await store.save("paper-A", update(expected_baseline_revision=restarted.revision), restarted)).resource_version == 1
        await redis.aclose()
    asyncio.run(run())


def test_atr_watermark_survives_migration_without_false_exit_after_reopen():
    engine = RiskEngine()
    engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
    identity = ("scope-a", "conid:1", "first")
    base = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                               execution_scope="scope-a", execution_identity=identity)
    assert engine.evaluate_position(base) == ()
    assert not engine._account_state
    assert engine.snapshot_rule_state("atr", execution_identity=identity)["trailing_stop_price"] == 104
    # Merely opening the settings UI or resolving a logical account did not opt in.
    assert any(a.action == RiskActionType.CLOSE_POSITION for event in engine.evaluate_position(replace(base, market_price=103))
               for a in event.actions)
    assert not engine._account_state
    # Start separately to test first opt-in occurs during a live position.
    other = RiskEngine()
    other.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
    assert other.evaluate_position(base) == ()
    chosen = RiskPositionExecutionPolicy(12, 6, 0.5)
    opted = replace(base, market_price=103, execution_policy=chosen)
    assert any(a.action == RiskActionType.CLOSE_POSITION for event in other.evaluate_position(opted)
               for a in event.actions)
    assert other.snapshot_rule_state("atr", execution_identity=identity)["trailing_stop_price"] == 104
    # Same quantity/cost, but next lifetime must initialize stop 97 rather than fire at 104.
    next_identity = ("scope-a", "conid:1", "second")
    assert other.evaluate_position(replace(opted, execution_identity=next_identity)) == ()
    assert other.snapshot_rule_state("atr", execution_identity=next_identity)["trailing_stop_price"] == 97


def test_verified_new_account_never_inherits_unbound_legacy_watermark():
    engine = RiskEngine()
    engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
    first = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                                execution_native_identity=("native-A", "conid:1", "first"))
    assert engine.evaluate_position(first) == ()
    assert engine.snapshot_rule_state("atr")["trailing_stop_price"] == 104
    second = replace(first, market_price=103, execution_native_identity=("native-B", "conid:1", "second"),
                     execution_identity=("scope-b", "conid:1", "second"),
                     execution_policy=RiskPositionExecutionPolicy(8, 4, .5))
    assert engine.evaluate_position(second) == ()
    assert engine.snapshot_rule_state("atr", execution_identity=second.execution_identity)["trailing_stop_price"] == 97


def test_unavailable_logical_binding_keeps_exact_native_position_watermark():
    engine = RiskEngine()
    engine.upsert_rule(RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2}))
    selected = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                                   execution_native_identity=("native-A", "conid:1", "first"),
                                   execution_identity=("scope-a", "conid:1", "first"),
                                   execution_policy=RiskPositionExecutionPolicy(8, 4, .5))
    assert engine.evaluate_position(selected) == ()
    interim = replace(selected, market_price=103, execution_identity=None, execution_policy=None)
    assert any(a.action == RiskActionType.CLOSE_POSITION for event in engine.evaluate_position(interim)
               for a in event.actions)
    assert engine.snapshot_rule_state("atr", execution_identity=selected.execution_identity)["trailing_stop_price"] == 104


def test_read_only_atr_summary_with_partial_identity_cannot_reset_established_stop():
    engine = RiskEngine()
    rule = RiskRule(id="atr", symbol="MNQ", rule_type="atr_trailing", atr_params={"multiplier": 2})
    engine.upsert_rule(rule)
    exact = ("scope-a", "conid:1", "native-first")
    ctx = PositionRiskContext(symbol="MNQ", quantity=2, avg_cost=100, market_price=110, atr_value=3,
                              execution_scope="scope-a", execution_identity=exact)
    assert engine.evaluate_position(ctx) == ()
    mismatched = replace(ctx, execution_identity=("scope-a", "conid:1", "opened:placeholder"), market_price=103)
    assert engine.preview_atr_trailing_state(rule, mismatched, update_state=False)["trailing_stop_price"] == 97
    assert engine.snapshot_rule_state("atr", execution_identity=exact)["trailing_stop_price"] == 104
    assert engine.evaluate_position(replace(ctx, market_price=103))
