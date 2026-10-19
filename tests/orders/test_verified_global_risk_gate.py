import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from algo_trader_broker_sdk import AccountSummaryItem
from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderType
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from src.risk_service.global_state import GlobalRiskCache

ADAPTER, LOGICAL, ACCOUNT = "test_profile", "logical-a", "SYNTHETIC_A"


class Redis:
    def __init__(self):
        self.values = {}
        self.error_key = None
        self.reads = []

    async def get(self, key):
        self.reads.append(key)
        if self.error_key == key:
            raise RuntimeError("untrusted backend error " + ACCOUNT)
        return self.values.get(key)

    async def set(self, key, value, **kwargs):
        self.values[key] = value

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)

    async def expire(self, *_args):
        pass


class Broker:
    def __init__(self):
        self.account, self.marker, self.reads, self.closed = ACCOUNT, "true", 0, 0

    async def get_account_summary(self, account):
        assert account is None
        self.reads += 1
        return [
            AccountSummaryItem(self.account, key, value, "")
            for key, value in {
                "BrokerAdapterId": ADAPTER,
                "BrokerProfileId": ADAPTER,
                "BrokerAccountId": LOGICAL,
                "BrokerAccountIdentityVerified": self.marker,
            }.items()
        ]

    async def close(self):
        self.closed += 1


async def scenario():
    redis = Redis()

    async def get_client():
        return redis

    manager = SimpleNamespace(get_client=get_client)
    cache = GlobalRiskCache(manager)
    scope = await cache.bind_scope(
        adapter_id=ADAPTER,
        account=ACCOUNT,
        broker_account_id=LOGICAL,
        broker_account_identity_verified=True,
    )
    await cache.set_day_initial_equity(100)
    await cache.set_trade_evidence_verified(True)
    broker = Broker()
    service = OrderExecutionService(
        repository=SimpleNamespace(), settings=OrdersServiceSettings(), redis_manager=manager
    )
    service._broker_manifest_cache = {"adapter_id": ADAPTER, "environment": "PAPER"}
    service._ib_client = broker
    return cache, scope, redis, broker, service


def submission(**kwargs):
    return OrderSubmission(
        symbol="TEST", side=OrderSide.BUY, quantity=1, order_type=OrderType.MARKET, **kwargs
    )


def test_real_risk_cache_ready_proof_reaches_orders_without_new_client():
    async def run():
        cache, _, _, broker, service = await scenario()
        assert not await cache.is_daily_halt()

        def forbidden():
            raise AssertionError("existing broker must be reused")

        service._ib_client_factory = forbidden
        await service._enforce_global_risk_gate(submission())
        await service._enforce_global_risk_gate(submission(account=ACCOUNT))
        assert broker.reads == 2 and broker.closed == 0

    asyncio.run(run())


@pytest.mark.parametrize("missing", ["metadata", "source", "baseline", "evidence"])
def test_missing_v2_evidence_blocks_new_entries(missing):
    async def run():
        cache, scope, redis, _, service = await scenario()
        if missing == "metadata":
            redis.values.pop(f"risk:global:scope_identity:{scope}")
        elif missing == "source":
            key = f"risk:global:scope_identity:{scope}"
            metadata = json.loads(redis.values[key])
            metadata["sourceBindingVerified"] = "true"
            redis.values[key] = json.dumps(metadata)
        elif missing == "baseline":
            await cache.clear_day_initial_equity()
        else:
            await cache.set_trade_evidence_verified(False)
        assert await cache.is_daily_halt()
        with pytest.raises(OrderExecutionError, match="risk_global_.*unverified"):
            await service._enforce_global_risk_gate(submission())

    asyncio.run(run())


@pytest.mark.parametrize("baseline", ["0", "-1", "nan", "inf", "invalid"])
def test_bad_equity_baseline_is_never_ready(baseline):
    async def run():
        _, scope, redis, _, service = await scenario()
        redis.values[f"risk:global:today:initial_equity:{scope}"] = baseline
        with pytest.raises(OrderExecutionError, match="risk_global_evidence_unverified"):
            await service._enforce_global_risk_gate(submission())

    asyncio.run(run())


@pytest.mark.parametrize("namespace", ["v2", "legacy"])
@pytest.mark.parametrize("kind", ["daily", "until"])
def test_existing_halts_enforced_with_ready_new_identity(namespace, kind):
    async def run():
        _, scope, redis, _, service = await scenario()
        target = scope if namespace == "v2" else f"account:{LOGICAL}"
        key = f"risk:global:halt:{'daily_active' if kind == 'daily' else 'until'}:{target}"
        redis.values[key] = (
            "1"
            if kind == "daily"
            else (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        )
        with pytest.raises(OrderExecutionError, match="risk_global_halt"):
            await service._enforce_global_risk_gate(submission())

    asyncio.run(run())


def test_metadata_cannot_redirect_derived_legacy_halt():
    async def run():
        _, scope, redis, _, service = await scenario()
        key = f"risk:global:scope_identity:{scope}"
        metadata = json.loads(redis.values[key])
        metadata["legacy_scope"] = "wrong-safe-account"
        redis.values[key] = json.dumps(metadata)
        redis.values[f"risk:global:halt:daily_active:account:{LOGICAL}"] = "1"
        with pytest.raises(OrderExecutionError, match="risk_global_halt"):
            await service._enforce_global_risk_gate(submission())
        assert not any("wrong-safe-account" in key for key in redis.reads)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["different_actual", "old_producer", "requested_account"])
def test_live_broker_identity_must_match_scope_and_submission(mode):
    async def run():
        _, _, _, broker, service = await scenario()
        request = submission()
        if mode == "different_actual":
            broker.account = "SYNTHETIC_B"
        elif mode == "old_producer":
            broker.marker = ""
        else:
            request.account = "SYNTHETIC_B"
        with pytest.raises(
            OrderExecutionError, match="risk_global_(identity_unverified|state_unavailable)"
        ) as failure:
            await service._enforce_global_risk_gate(request)
        assert "SYNTHETIC" not in str(failure.value)

    asyncio.run(run())


def test_same_account_reconnection_preserves_scope_and_halt():
    async def run():
        cache, scope, redis, _, service = await scenario()
        await cache.set_daily_halt(True)
        rebuilt = await cache.bind_scope(
            adapter_id=ADAPTER,
            account=ACCOUNT,
            broker_account_id=LOGICAL,
            broker_account_identity_verified=True,
        )
        service._ib_client = Broker()
        assert rebuilt == scope
        with pytest.raises(OrderExecutionError, match="risk_global_halt"):
            await service._enforce_global_risk_gate(submission())
        assert redis.values[f"risk:global:halt:daily_active:{scope}"] == "1"

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["redis", "malformed_until", "scope_switch"])
def test_v2_read_errors_and_scope_switch_fail_closed(failure):
    async def run():
        _, scope, redis, broker, service = await scenario()
        if failure == "redis":
            redis.error_key = f"risk:global:today:initial_equity:{scope}"
        elif failure == "malformed_until":
            redis.values[f"risk:global:halt:until:{scope}"] = "invalid"
        else:
            original = broker.get_account_summary

            async def changed(account):
                rows = await original(account)
                redis.values[f"risk:global:adapter_scope:{ADAPTER}"] = "v2:changed"
                return rows

            broker.get_account_summary = changed
        with pytest.raises(OrderExecutionError) as error:
            await service._enforce_global_risk_gate(submission())
        assert ACCOUNT not in str(error.value)

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_temporary_read_only_client_is_always_closed(fail):
    async def run():
        _, _, _, broker, service = await scenario()
        service._ib_client = None
        service._ib_client_factory = lambda: broker
        if fail:
            broker.marker = ""
        if fail:
            with pytest.raises(OrderExecutionError):
                await service._enforce_global_risk_gate(submission())
        else:
            await service._enforce_global_risk_gate(submission())
        assert broker.closed == 1 and service._ib_client is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["manager_missing", "manager_error", "scope_error", "scope_timeout", "scope_missing"]
)
@pytest.mark.parametrize("reduce_only", [True, False])
def test_risk_state_faults_block_entries_but_never_reduce_only(failure, reduce_only):
    async def run():
        _, _, redis, broker, service = await scenario()
        if failure == "manager_missing":
            service._redis_manager = None
        elif failure == "manager_error":

            async def broken():
                raise RuntimeError(ACCOUNT)

            service._redis_manager = SimpleNamespace(get_client=broken)
        elif failure == "scope_error":
            redis.error_key = f"risk:global:adapter_scope:{ADAPTER}"
        elif failure == "scope_timeout":

            async def timeout(_key):
                raise asyncio.TimeoutError(ACCOUNT)

            redis.get = timeout
        else:
            redis.values.pop(f"risk:global:adapter_scope:{ADAPTER}")
        if reduce_only:
            await service._enforce_global_risk_gate(
                submission(reduce_only=True, account="SYNTHETIC_B")
            )
            assert redis.reads == [] and broker.reads == 0
        else:
            with pytest.raises(OrderExecutionError) as error:
                await service._enforce_global_risk_gate(submission())
            assert ACCOUNT not in str(error.value)

    asyncio.run(run())


def test_legacy_scope_normal_behavior_kept_without_v2_broker_reads():
    async def run():
        _, _, redis, broker, service = await scenario()
        redis.values[f"risk:global:adapter_scope:{ADAPTER}"] = "legacy-scope"
        await service._enforce_global_risk_gate(submission())
        redis.values["risk:global:halt:daily_active:legacy-scope"] = "1"
        with pytest.raises(OrderExecutionError, match="risk_global_halt"):
            await service._enforce_global_risk_gate(submission())
        assert broker.reads == 0

    asyncio.run(run())
