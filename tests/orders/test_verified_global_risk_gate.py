"""Real Orders admission preserves pre-BUG310 policy; all effects are mocked."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from ati_shared_sdk.common.account_risk_scope import build_account_risk_scope
from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderType
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission

ADAPTER, LOGICAL, ACCOUNT = "test_profile", "logical-a", "SYNTHETIC_A"


class Redis:
    def __init__(self):
        self.values, self.reads = {}, []
        self.error_key = None

    async def get(self, key):
        self.reads.append(key)
        if self.error_key == key:
            raise RuntimeError("synthetic unavailable state")
        return self.values.get(key)


def scenario():
    redis = Redis()
    scope, identity = build_account_risk_scope(
        adapter_id=ADAPTER, account=ACCOUNT, broker_account_id=LOGICAL,
    )
    redis.values = {
        f"risk:global:adapter_scope:{ADAPTER}": scope,
        f"risk:global:scope_identity:{scope}": json.dumps(identity),
        f"risk:global:today:initial_equity:{scope}": "100",
        f"risk:account:trade_loss_evidence:{scope}": "VERIFIED",
    }
    manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
    service = OrderExecutionService(
        repository=SimpleNamespace(), settings=OrdersServiceSettings(), redis_manager=manager,
    )
    service._broker_manifest_cache = {"adapter_id": ADAPTER, "environment": "PAPER", "capabilities": {"requires_explicit_asset_class": False, "asset_classes": ["STK"], "order_types": ["MKT"], "time_in_force": ["DAY"]}}
    broker = SimpleNamespace(get_account_summary=AsyncMock(side_effect=AssertionError(
        "Admission must not request a new Broker identity proof")), close=AsyncMock())
    service._ib_client = broker
    return scope, redis, broker, service


def submission(**kwargs):
    return OrderSubmission(
        symbol="TEST", side=OrderSide.BUY, quantity=1, order_type=OrderType.MARKET, **kwargs,
    )


def alter_readiness(kind, scope, redis, service):
    if kind == "metadata":
        redis.values.pop(f"risk:global:scope_identity:{scope}")
    elif kind == "source":
        key = f"risk:global:scope_identity:{scope}"
        metadata = json.loads(redis.values[key])
        metadata["sourceBindingVerified"] = False
        redis.values[key] = json.dumps(metadata)
    elif kind == "baseline":
        redis.values.pop(f"risk:global:today:initial_equity:{scope}")
    elif kind == "history":
        redis.values[f"risk:account:trade_loss_evidence:{scope}"] = "UNVERIFIED"
    elif kind == "old_risk":
        redis.values = {f"risk:global:adapter_scope:{ADAPTER}": "account:logical-a"}
    elif kind == "old_broker":
        service._ib_client = None
        service._ib_client_factory = Mock(side_effect=AssertionError("no identity client"))
    elif kind == "all":
        redis.values = {f"risk:global:adapter_scope:{ADAPTER}": scope}
    elif kind == "manager_missing":
        service._redis_manager = None
    elif kind == "manager_error":
        service._redis_manager.get_client.side_effect = RuntimeError("Redis unavailable")
    elif kind == "scope_error":
        redis.error_key = f"risk:global:adapter_scope:{ADAPTER}"
    elif kind == "halt_error":
        redis.error_key = f"risk:global:halt:daily_active:{scope}"
    elif kind == "scope_missing":
        redis.values.pop(f"risk:global:adapter_scope:{ADAPTER}")
    else:
        raise AssertionError(kind)


@pytest.mark.parametrize("missing", [
    "metadata", "source", "baseline", "history", "old_risk", "old_broker", "all",
])
def test_no_readiness_evidence_is_required_for_admission(missing):
    scope, redis, broker, service = scenario()
    alter_readiness(missing, scope, redis, service)
    before = dict(redis.values)
    asyncio.run(service._enforce_global_risk_gate(submission()))
    assert redis.values == before
    broker.get_account_summary.assert_not_called()
    assert all(":scope_identity:" not in key and ":initial_equity:" not in key
               and ":trade_loss_evidence:" not in key for key in redis.reads)


@pytest.mark.parametrize("baseline", [None, "0", "-1", "nan", "inf", "invalid"])
def test_baseline_diagnostics_cannot_become_an_entry_condition(baseline):
    scope, redis, _, service = scenario()
    redis.values[f"risk:global:today:initial_equity:{scope}"] = baseline
    asyncio.run(service._enforce_global_risk_gate(submission()))


@pytest.mark.parametrize("kind", ["daily", "until"])
@pytest.mark.parametrize("scope_kind", ["v2", "legacy"])
def test_current_persisted_halt_remains_enforced_without_readiness(kind, scope_kind):
    scope, redis, _, service = scenario()
    if scope_kind == "legacy":
        scope = f"account:{LOGICAL}"
    key = f"risk:global:halt:{'daily_active' if kind == 'daily' else 'until'}:{scope}"
    redis.values = {
        f"risk:global:adapter_scope:{ADAPTER}": scope,
        key: "1" if kind == "daily" else (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }
    before = dict(redis.values)
    with pytest.raises(OrderExecutionError, match="risk_global_halt"):
        asyncio.run(service._enforce_global_risk_gate(submission()))
    assert redis.values == before


@pytest.mark.parametrize("daily,until,blocked", [
    ("broken", "broken", False), ("0", "broken", False),
    ("1", "broken", True),
    ("broken", "2999-01-01T00:00:00+00:00", True),
    (None, "2020-01-01T00:00:00+00:00", False),
])
def test_unknown_state_is_not_a_halt_and_cannot_erase_an_explicit_halt(daily, until, blocked):
    scope, redis, _, service = scenario()
    redis.values[f"risk:global:halt:daily_active:{scope}"] = daily
    redis.values[f"risk:global:halt:until:{scope}"] = until
    if blocked:
        with pytest.raises(OrderExecutionError, match="risk_global_halt"):
            asyncio.run(service._enforce_global_risk_gate(submission()))
    else:
        asyncio.run(service._enforce_global_risk_gate(submission()))


def test_old_logical_scope_halt_is_not_inherited_by_new_actual_account():
    scope, redis, _, service = scenario()
    redis.values[f"risk:global:halt:daily_active:account:{LOGICAL}"] = "1"
    old_scope, _ = build_account_risk_scope(
        adapter_id=ADAPTER, account="SYNTHETIC_PREVIOUS_ACCOUNT", broker_account_id=LOGICAL,
    )
    redis.values[f"risk:global:halt:daily_active:{old_scope}"] = "1"
    before = dict(redis.values)
    asyncio.run(service._enforce_global_risk_gate(submission()))
    assert redis.values == before and old_scope != scope
    assert f"risk:global:halt:daily_active:account:{LOGICAL}" not in redis.reads
    assert f"risk:global:halt:daily_active:{old_scope}" not in redis.reads


@pytest.mark.parametrize("failure", ["manager_missing", "manager_error", "scope_error", "halt_error"])
@pytest.mark.parametrize("sec_type", ["STK", "FUT", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"])
def test_original_redis_failure_policy_is_preserved(failure, sec_type):
    scope, redis, _, service = scenario()
    alter_readiness(failure, scope, redis, service)
    if sec_type == "CRYPTO_PERPETUAL":
        with pytest.raises(OrderExecutionError, match="risk_global_state_unavailable"):
            asyncio.run(service._enforce_global_risk_gate(submission(sec_type=sec_type)))
    else:
        asyncio.run(service._enforce_global_risk_gate(submission(sec_type=sec_type)))


def test_preexisting_missing_scope_rejection_is_unchanged():
    scope, redis, _, service = scenario()
    alter_readiness("scope_missing", scope, redis, service)
    with pytest.raises(OrderExecutionError, match="risk_global_scope_unavailable"):
        asyncio.run(service._enforce_global_risk_gate(submission()))


@pytest.mark.parametrize("failure", ["manager_missing", "manager_error", "scope_error", "scope_missing", "all", "current_halt"])
@pytest.mark.parametrize("sec_type", ["STK", "CRYPTO_PERPETUAL"])
def test_reduce_only_still_returns_before_dependencies(failure, sec_type):
    scope, redis, broker, service = scenario()
    if failure == "current_halt":
        redis.values[f"risk:global:halt:daily_active:{scope}"] = "1"
    else:
        alter_readiness(failure, scope, redis, service)
    asyncio.run(service._enforce_global_risk_gate(submission(reduce_only=True, sec_type=sec_type)))
    assert redis.reads == []
    broker.get_account_summary.assert_not_called()


@pytest.mark.parametrize("condition", [
    "metadata", "source", "baseline", "history", "old_risk", "old_broker", "all",
    "manager_missing", "manager_error", "scope_error", "halt_error", "current_halt",
])
def test_real_submit_order_admission_without_readiness_gate(condition):
    async def run():
        scope, redis, _, service = scenario()
        if condition == "current_halt":
            redis.values[f"risk:global:halt:daily_active:{scope}"] = "1"
        else:
            alter_readiness(condition, scope, redis, service)
        # Unrelated persistence/dispatch boundaries only: real submit_order,
        # _submit_order and the risk gate run unchanged, with no live broker.
        service._ensure_broker_switch_allows_submission = AsyncMock()
        service._create_pending_record = AsyncMock(return_value=SimpleNamespace(id=None))
        service._submit_to_ib = AsyncMock(return_value=object())
        expected = OrderRecord(symbol="TEST")
        service._finalise_submission = AsyncMock(return_value=expected)
        service._maybe_schedule_market_timeout = Mock()
        if condition == "current_halt":
            with pytest.raises(OrderExecutionError, match="risk_global_halt"):
                await service.submit_order(submission(sec_type="STK"))
            service._create_pending_record.assert_not_called()
            service._submit_to_ib.assert_not_called()
        else:
            assert await service.submit_order(submission(sec_type="STK")) is expected
            service._create_pending_record.assert_awaited_once()
            service._submit_to_ib.assert_awaited_once()
    asyncio.run(run())
