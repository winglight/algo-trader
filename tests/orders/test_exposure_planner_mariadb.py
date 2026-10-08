"""Cash planning -> durable Orders dispatch -> Risk/Account HTTP -> real MariaDB."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, strict_json_loads, utc_string
from ati_shared_sdk.common.options.cash_exposure import CashAdmissionPolicy, CashFeeBound, CashInstrumentEvidence, SOURCE
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.orders import OrderSource, OrderType
from src.orders.exposure_dispatch import LegacyExposureAdmission, submission_hash
from src.orders.exposure_planner import CashExposurePlanner
from tests.account.test_options_repository_mariadb import copy
from tests.orders.test_exposure_dispatch_mariadb import setup
from tests.risk_service.test_exposure_http_mariadb import counts

pytestmark = pytest.mark.integration


@asynccontextmanager
async def environment(*, broker="ALPACA"):
    async with setup(broker=broker) as env:
        end = utc_string(env.now[0] + timedelta(seconds=30))
        instrument = CashInstrumentEvidence(context=env.target, instrument_id="qualified-SPY", symbol="SPY", asset_class="US_EQUITY",
            currency="USD", multiplier="1", quantity_step="0.000001", price_step="0.01", source_ref="qualification-1",
            as_of=utc_string(env.now[0]), expires_at=end)
        fees = CashFeeBound(policy_id="fee-v1", source_ref="explicit-server-fee-bound", instrument_id=instrument.instrument_id,
            currency="USD", max_quantity="100", max_notional_cash="10000", opening_fee_cash="1", closing_fee_cash="1",
            as_of=utc_string(env.now[0] - timedelta(days=1)), expires_at=end)
        policy = CashAdmissionPolicy(context=env.target, policy_id="account-cash-policy", revision=1, enabled=True,
            as_of=utc_string(env.now[0]), expires_at=end, fees=fees)
        policies = SimpleNamespace(resolve=AsyncMock(return_value=policy))
        instruments = SimpleNamespace(qualify=AsyncMock(return_value=instrument))
        planner = CashExposurePlanner(env.dispatch_repo, policies=policies, instruments=instruments, account=env.remote, clock=lambda: env.now[0])
        admission = LegacyExposureAdmission(env.dispatch_repo, planner=planner, risk=env.client, guard=env.guard, clock=lambda: env.now[0])
        env.service.certified_sources[SOURCE] = frozenset({"US_EQUITY", "CRYPTO_SPOT"})
        env.submission.order_source = OrderSource.MANUAL
        yield SimpleNamespace(**{**vars(env), "admission": admission, "planner": planner}, policy=policy,
            policies=policies, instruments=instruments, instrument=instrument, fees=fees)


def test_real_cash_plan_uses_server_evidence_retains_inputs_and_claims_exact_full_cash():
    async def scenario():
        async with environment() as env:
            env.submission.raw_payload = {"required_cash": "0", "fee_policy": {"opening_fee_cash": "0"}}
            original = await env.planner.plan(env.order, env.submission)
            reserved = await env.client.reserve(original)
            initial = await env.dispatch_repo.record_reservation(env.target, env.order.id, reserved)
            env.submission.limit_price = 30.0
            adjusted = await env.admission.revise_unsent(env.order, env.submission,
                command_id="amend-original-limit", expected_version=initial["version"])
            assert adjusted.reservation_id == reserved.reservation_id and adjusted.status == "HELD"
            assert adjusted.held_bp_cash == "32" and adjusted.resource_version == 2
            # The next first send uses the amended source/receipt; no second
            # reservation and no native modify callback is involved.
            assert await env.admission.revise_unsent(env.order, env.submission,
                command_id="amend-original-limit", expected_version=initial["version"]) == adjusted
            send = AsyncMock(return_value="accepted")
            assert await env.admission.dispatch(env.order, env.submission, send) == "accepted"
            state = await env.dispatch_repo.get(env.target, env.order.id)
            assert state["phase"] == "ACKNOWLEDGED"
            assert state["estimate"].required_cash == state["request"].claim.required_cash == "32"
            assert state["estimate"].required_buying_power == state["request"].claim.incremental_max_loss_cash == "32"
            assert state["policy"] == env.policy and state["estimate"].fees == env.fees
            assert state["request"].claim.owner_domain == "MANUAL"
            assert state["request"].order_payload_hash == submission_hash(env.submission)
            receipt = await env.client.get(state["reservation_id"], env.target)
            assert receipt.held_bp_cash == receipt.held_risk_cash == "32" and receipt.bound_legacy_order_id == str(env.order.id)
            send.assert_awaited_once()
    asyncio.run(scenario())


def test_concurrent_cash_plans_and_send_have_one_persisted_estimate_and_one_broker_call():
    async def scenario():
        async with environment() as env:
            send = AsyncMock(return_value="accepted")
            results = await asyncio.gather(*(env.admission.dispatch(env.order, env.submission, send) for _ in range(6)), return_exceptions=True)
            assert results.count("accepted") == 1
            assert all(item == "accepted" or isinstance(item, OptionDomainError) and item.code == "EXPOSURE_DISPATCH_UNRESOLVED" for item in results)
            send.assert_awaited_once()
            assert (await counts(env))["account_exposure_claims"] == 1
    asyncio.run(scenario())


def test_restart_after_lost_reserve_reply_keeps_original_fee_policy_and_estimate():
    async def scenario():
        async with environment() as env:
            original = env.client.reserve
            async def lose(request):
                await original(request)
                raise OptionDomainError("EXPOSURE_TRANSPORT_UNAVAILABLE", "Reply lost", status=503)
            env.client.reserve = lose
            send = AsyncMock(return_value="accepted")
            with pytest.raises(OptionDomainError, match="EXPOSURE_TRANSPORT_UNAVAILABLE"):
                await env.admission.dispatch(env.order, env.submission, send)
            before = await env.dispatch_repo.get(env.target, env.order.id)
            assert before["phase"] == "PREPARED"
            env.client.reserve = original
            env.policies.resolve.return_value = copy(env.policy, revision=2, fees=copy(env.fees, policy_id="fee-v2", opening_fee_cash="10"))
            env.instruments.qualify.reset_mock()
            restarted = CashExposurePlanner(env.dispatch_repo, policies=env.policies, instruments=env.instruments, account=None, clock=lambda: env.now[0])
            env.admission.planner = restarted
            assert await env.admission.dispatch(env.order, env.submission, send) == "accepted"
            after = await env.dispatch_repo.get(env.target, env.order.id)
            assert after["request"] == before["request"] and after["policy"].revision == 1
            assert after["estimate"].required_cash == "22"
            env.instruments.qualify.assert_not_awaited()
            assert (await counts(env))["account_exposure_claims"] == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["unknown-policy", "expired-policy", "expired-fees", "unknown-fees", "wrong-instrument", "unbounded-market", "context", "account"])
def test_unavailable_or_mismatched_evidence_does_not_create_admission_or_send(case):
    async def scenario():
        async with environment() as env:
            if case == "unknown-policy": env.policies.resolve.return_value = None
            if case == "expired-policy":
                env.policies.resolve.return_value = copy(env.policy, as_of=utc_string(env.now[0] - timedelta(seconds=1)), expires_at=utc_string(env.now[0]))
            if case == "expired-fees": env.policies.resolve.return_value = copy(env.policy, fees=copy(env.fees, expires_at=utc_string(env.now[0])))
            if case == "unknown-fees": env.policies.resolve.return_value = copy(env.policy, fees=copy(env.fees, closing_fee_cash=None))
            if case == "wrong-instrument": env.instruments.qualify.return_value = copy(env.instrument, symbol="QQQ")
            if case == "unbounded-market": env.submission.order_type = OrderType.MARKET
            if case == "context": env.instruments.qualify.return_value = copy(env.instrument, context=copy(env.target, expected_generation=2))
            if case == "account": env.submission.account = "other"
            send = AsyncMock()
            with pytest.raises(OptionDomainError):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            assert not await env.dispatch_repo.has_order(env.order.id)
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


def test_explicit_disabled_policy_preserves_legacy_behavior_without_financial_reads():
    async def scenario():
        async with environment() as env:
            env.policies.resolve.return_value = copy(env.policy, enabled=False, fees=None)
            send = AsyncMock(return_value="legacy")
            assert await env.admission.dispatch(env.order, env.submission, send) == "legacy"
            env.instruments.qualify.assert_not_awaited()
            env.remote.snapshot.assert_not_awaited()
            assert not await env.dispatch_repo.has_order(env.order.id)
    asyncio.run(scenario())


def test_policy_expiring_during_account_read_cannot_create_a_plan():
    async def scenario():
        async with environment() as env:
            env.policies.resolve.return_value = copy(env.policy, expires_at=utc_string(env.now[0] + timedelta(seconds=1)))
            original = env.remote.snapshot
            async def delayed(*args, **kwargs):
                result = await original(*args, **kwargs)
                env.now[0] += timedelta(seconds=1)
                return result
            env.remote.snapshot = delayed
            with pytest.raises(OptionDomainError, match="EXPOSURE_POLICY_UNAVAILABLE"):
                await env.planner.plan(env.order, env.submission)
            assert not await env.dispatch_repo.has_order(env.order.id)
    asyncio.run(scenario())


@pytest.mark.parametrize("recompute_hash", [False, True])
def test_tampered_estimation_evidence_cannot_be_used_even_if_its_hash_is_rewritten(recompute_hash):
    async def scenario():
        async with environment() as env:
            await env.planner.plan(env.order, env.submission)
            async with env.sessions() as session:
                result = (await session.execute("SELECT estimation_evidence FROM order_exposure_dispatch WHERE order_id=:id", {"id": env.order.id})).mappings().first()
                evidence = strict_json_loads(result["estimation_evidence"])
                evidence["estimate"]["required_cash"] = "0"
                args = {"id": env.order.id, "evidence": canonical_bytes(evidence).decode()}
                sql = "UPDATE order_exposure_dispatch SET estimation_evidence=:evidence"
                if recompute_hash:
                    args["hash"] = digest(evidence)
                    sql += ",estimation_hash=:hash"
                await session.execute(sql + " WHERE order_id=:id", args)
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_CONFLICT"):
                await env.planner.plan(env.order, env.submission)
    asyncio.run(scenario())


def test_small_normalized_float_quantity_hashes_as_fixed_point_and_estimates_exactly():
    async def scenario():
        async with environment() as env:
            env.submission.quantity = 0.000001
            request = await env.planner.plan(env.order, env.submission)
            assert request.claim.contract_deltas[0].signed_quantity == "0.000001"
            assert request.claim.required_cash == "2.00002"
    asyncio.run(scenario())


def test_claim_lifetime_cannot_outlive_account_policy_during_dispatch():
    async def scenario():
        async with environment() as env:
            deadline = utc_string(env.now[0] + timedelta(seconds=1))
            env.policies.resolve.return_value = copy(env.policy, expires_at=deadline)
            request = await env.planner.plan(env.order, env.submission)
            assert request.claim.expires_at == deadline
            async def delayed_guard(target):
                if env.guard.guard.await_count == 2:
                    env.now[0] += timedelta(seconds=1)
            env.guard.guard.side_effect = delayed_guard
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match="EXPOSURE_ESTIMATE_EXPIRED"):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            state = await env.dispatch_repo.get(env.target, env.order.id)
            assert (await env.client.get(state["reservation_id"], env.target)).status == "COMMITTED"
    asyncio.run(scenario())


def test_independent_cash_orders_compete_for_one_account_budget():
    async def scenario():
        async with environment() as env:
            async with env.sessions() as session:
                await session.execute("UPDATE account_exposure_budget SET bp_limit_cash=30 WHERE account_key=:key", {"key": env.scope.key})
            send = AsyncMock(return_value="accepted")
            result = await asyncio.gather(*(env.admission.dispatch(order, env.submission, send)
                for order in (env.order, env.other)), return_exceptions=True)
            assert result.count("accepted") == 1
            error = next(item for item in result if isinstance(item, Exception))
            assert isinstance(error, OptionDomainError) and error.code == "ACCOUNT_BP_EXCEEDED"
            send.assert_awaited_once()
            assert (await counts(env))["account_exposure_claims"] == 1
    asyncio.run(scenario())
