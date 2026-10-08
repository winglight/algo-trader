"""Real Orders dispatch journal -> Risk HTTP -> Account HTTP -> isolated MariaDB."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.orders import OrderSide, OrderType
from src.orders.exposure_dispatch import ExposureDispatchRepository, LegacyExposureAdmission, submission_hash
from src.orders.service import OrderSubmission
from tests.account.test_options_repository_mariadb import copy
from tests.risk_service.test_exposure_http_mariadb import environment, reserve_request, counts, next_checkpoint

pytestmark = pytest.mark.integration


@asynccontextmanager
async def setup(*, broker="ALPACA"):
    async with environment(broker=broker) as env:
        sql = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
        block = sql.split("-- ATI_OPTIONS_V9_LEGACY_ADMISSION_BEGIN")[1].split("-- ATI_OPTIONS_V9_LEGACY_ADMISSION_END")[0]
        block += sql.split("-- ATI_OPTIONS_V9_CASH_ESTIMATION_BEGIN")[1].split("-- ATI_OPTIONS_V9_CASH_ESTIMATION_END")[0]
        order_ids = []
        async with env.sessions() as session:
            for name in ("orders", "option_order_account", "order_delivery_close"):
                await session.execute(re.search(r"CREATE TABLE IF NOT EXISTS " + name + r" \([\s\S]*?\n\)(?: ENGINE=[^;]+)?;", sql).group())
            for stmt in block.split(";"):
                if stmt.strip(): await session.execute(stmt)
            for _ in range(2):
                await session.execute("INSERT INTO orders (adapter_id,adapter_metadata,symbol,status) VALUES ('alpaca_paper','{}','SPY','PendingSubmit')")
                order_ids.append((await session.execute("SELECT LAST_INSERT_ID() AS id")).mappings().first()["id"])
        repo = ExposureDispatchRepository(env.sessions)
        submission = OrderSubmission(symbol="SPY", sec_type="STK", side=OrderSide.BUY, quantity=1., order_type=OrderType.LIMIT,
            limit_price=20., exchange="SMART", currency="USD", client_order_id=env.scope.account_id)
        request = copy(reserve_request(env), order_payload_hash=submission_hash(submission))
        planner = SimpleNamespace(plan=AsyncMock(return_value=request))
        guard = SimpleNamespace(guard=AsyncMock())
        admission = LegacyExposureAdmission(repo, planner=planner, risk=env.client, guard=guard, clock=lambda: env.now[0])
        try:
            yield SimpleNamespace(**vars(env), dispatch_repo=repo, submission=submission, request=request, planner=planner,
                guard=guard, admission=admission, order=SimpleNamespace(id=order_ids[0]), other=SimpleNamespace(id=order_ids[1]))
        finally:
            async with env.sessions() as session:
                await session.execute("DELETE FROM order_exposure_amendment WHERE account_key=:key", {"key": env.scope.key})
                await session.execute("DELETE FROM order_exposure_dispatch WHERE account_key=:key", {"key": env.scope.key})
                await session.execute("DELETE FROM option_order_account WHERE account_key=:key", {"key": env.scope.key})
                for identifier in order_ids:
                    await session.execute("DELETE FROM orders WHERE id=:id", {"id": identifier})


def test_concurrent_workers_cross_send_boundary_once_and_restart_never_resubmits():
    async def scenario():
        async with setup() as env:
            async def broker(intent):
                assert intent.order_id == env.order.id
                row = await env.dispatch_repo.get(env.target, env.order.id)
                assert row["phase"] == "SENDING"
                receipt = await env.client.get(row["reservation_id"], env.target)
                assert receipt.status == "COMMITTED" and receipt.bound_legacy_order_id == str(env.order.id)
                return "broker-accepted"
            send = AsyncMock(side_effect=broker)
            results = await asyncio.gather(*(env.admission.dispatch(env.order, env.submission, send) for _ in range(6)), return_exceptions=True)
            assert results.count("broker-accepted") == 1
            assert all(result == "broker-accepted" or isinstance(result, OptionDomainError) and result.code == "EXPOSURE_DISPATCH_UNRESOLVED" for result in results)
            send.assert_awaited_once()
            assert (await env.dispatch_repo.get(env.target, env.order.id))["phase"] == "ACKNOWLEDGED"
            totals = await counts(env)
            assert totals["account_exposure_claims"] == 1 and totals["risk_exposure_command"] >= 3
            restarted = LegacyExposureAdmission(ExposureDispatchRepository(env.sessions), planner=env.planner, risk=env.client, guard=env.guard, clock=lambda: env.now[0])
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_UNRESOLVED"):
                await restarted.dispatch(env.order, env.submission, send)
            send.assert_awaited_once()
    asyncio.run(scenario())


@pytest.mark.parametrize("lost", ["reserve", "claim"])
def test_lost_risk_response_resumes_same_command_without_duplicate_reservation(lost):
    async def scenario():
        async with setup() as env:
            original = getattr(env.client, lost)
            async def lose(*args):
                await original(*args)
                raise OptionDomainError("EXPOSURE_TRANSPORT_UNAVAILABLE", "Lost reply", status=503)
            setattr(env.client, lost, lose)
            send = AsyncMock(return_value="accepted")
            with pytest.raises(OptionDomainError, match="EXPOSURE_TRANSPORT_UNAVAILABLE"):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            setattr(env.client, lost, original)
            restarted = LegacyExposureAdmission(ExposureDispatchRepository(env.sessions), planner=env.planner, risk=env.client, guard=env.guard, clock=lambda: env.now[0])
            assert await restarted.dispatch(env.order, env.submission, send) == "accepted"
            send.assert_awaited_once()
            totals = await counts(env)
            assert totals["account_exposure_claims"] == 1 and totals["risk_exposure_command"] >= 3
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["timeout", "cancelled", "ack-write", "unknown-write"])
def test_unknown_submission_or_ack_persistence_failure_retains_claim_and_never_retries(failure):
    async def scenario():
        async with setup() as env:
            if failure == "ack-write":
                env.dispatch_repo.finish = AsyncMock(side_effect=RuntimeError("DB unavailable after send"))
                send = AsyncMock(return_value="accepted")
            else:
                send = AsyncMock(side_effect=asyncio.CancelledError() if failure == "cancelled" else TimeoutError("reply lost"))
                if failure == "unknown-write":
                    env.dispatch_repo.finish = AsyncMock(side_effect=RuntimeError("DB unavailable after timeout"))
            with pytest.raises(asyncio.CancelledError if failure == "cancelled" else OptionDomainError) as caught:
                await env.admission.dispatch(env.order, env.submission, send)
            if failure != "cancelled": assert caught.value.code == "EXPOSURE_DISPATCH_UNRESOLVED"
            repo = ExposureDispatchRepository(env.sessions)
            current = await repo.get(env.target, env.order.id)
            assert current["phase"] == ("SENDING" if failure in {"ack-write", "unknown-write"} else "UNKNOWN")
            claim = await env.client.get(current["reservation_id"], env.target)
            assert claim.status == "COMMITTED" and claim.remaining_bp_cash == "70"
            restarted = LegacyExposureAdmission(repo, planner=env.planner, risk=env.client, guard=env.guard, clock=lambda: env.now[0])
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_UNRESOLVED"):
                await restarted.dispatch(env.order, env.submission, send)
            send.assert_awaited_once()
    asyncio.run(scenario())


def test_mutated_submission_after_risk_approval_cannot_cross_send_boundary():
    async def scenario():
        async with setup() as env:
            async def mutate(target):
                if env.guard.guard.await_count == 2:
                    env.submission.limit_price = 21.
            env.guard.guard.side_effect = mutate
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match="CONTENT_HASH_CONFLICT"):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            assert (await env.dispatch_repo.get(env.target, env.order.id))["phase"] == "RESERVED"
    asyncio.run(scenario())


@pytest.mark.parametrize("change,code", [("halt", "ACCOUNT_HALTED"), ("checkpoint", "ACCOUNT_CHECKPOINT_CHANGED")])
def test_historical_claim_cannot_authorize_dispatch_after_account_changes(change, code):
    async def scenario():
        async with setup() as env:
            original = env.client.claim
            changed = False
            async def claim(*args):
                nonlocal changed
                result = await original(*args)
                if not changed:
                    changed = True
                    if change == "checkpoint":
                        await next_checkpoint(env)
                    else:
                        async with env.sessions() as session:
                            await session.execute("UPDATE account_exposure_budget SET global_halt=1 WHERE account_key=:key", {"key": env.scope.key})
                return result
            env.client.claim = claim
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match=code):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            state = await env.dispatch_repo.get(env.target, env.order.id)
            assert state["phase"] == "RESERVED"
            assert (await env.client.get(state["reservation_id"], env.target)).status == "COMMITTED"
            # Replaying the first successful command after a restart must still
            # perform another fresh check and must not release retained exposure.
            with pytest.raises(OptionDomainError, match=code):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
    asyncio.run(scenario())


def test_estimate_expiring_during_generation_check_never_crosses_send_boundary():
    async def scenario():
        async with setup() as env:
            env.planner.plan.return_value = copy(env.request, claim=copy(env.request.claim,
                expires_at=utc_string(env.now[0] + timedelta(seconds=2))))
            async def delayed_guard(target):
                if env.guard.guard.await_count == 2:
                    env.now[0] += timedelta(seconds=2)
            env.guard.guard.side_effect = delayed_guard
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match="EXPOSURE_ESTIMATE_EXPIRED"):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            state = await env.dispatch_repo.get(env.target, env.order.id)
            assert state["phase"] == "RESERVED"
            assert (await env.client.get(state["reservation_id"], env.target)).status == "COMMITTED"
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["payload", "expired"])
def test_changes_while_waiting_for_dispatch_lock_still_prevent_broker_send(change):
    async def scenario():
        async with setup() as env:
            original = env.dispatch_repo.begin_send
            async def delayed_begin(*args):
                await original(*args)
                if change == "payload": env.submission.limit_price = 21.
                else: env.now[0] += timedelta(seconds=30)
            env.dispatch_repo.begin_send = delayed_begin
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_UNRESOLVED"):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            assert (await env.dispatch_repo.get(env.target, env.order.id))["phase"] == "UNKNOWN"
    asyncio.run(scenario())


@pytest.mark.parametrize("change", [{"quantity": 2.}, {"side": OrderSide.SELL}, {"sec_type": "FUT"}, {"sec_type": "OPT"}, {"reduce_only": True}, {"position_effect": "CLOSE"}, {"account": "other"}])
def test_claim_cannot_misrepresent_actual_asset_quantity_reduction_or_account(change):
    async def scenario():
        async with setup() as env:
            for key, value in change.items(): setattr(env.submission, key, value)
            env.planner.plan.return_value = copy(env.request, order_payload_hash=submission_hash(env.submission))
            send = AsyncMock()
            with pytest.raises(OptionDomainError):
                await env.admission.dispatch(env.order, env.submission, send)
            send.assert_not_awaited()
            assert not await env.dispatch_repo.has_order(env.order.id)
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


def test_disabled_account_preserves_legacy_send_but_cannot_bypass_retained_admission():
    async def scenario():
        async with setup() as env:
            env.planner.plan.return_value = None
            send = AsyncMock(return_value="unchanged-legacy")
            assert await env.admission.dispatch(env.other, env.submission, send) == "unchanged-legacy"
            assert not any((await counts(env)).values())
            env.planner.plan.return_value = env.request
            await env.admission.dispatch(env.order, env.submission, send)
            env.planner.plan.return_value = None
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_UNRESOLVED"):
                await env.admission.dispatch(env.order, env.submission, send)
            assert send.await_count == 2
    asyncio.run(scenario())


def test_modification_needs_separate_adjustment_proof_and_changed_command_cannot_rebind_order():
    async def scenario():
        async with setup() as env:
            send = AsyncMock()
            with pytest.raises(OptionDomainError, match="EXPOSURE_MODIFICATION_REQUIRES_RECONCILIATION"):
                await env.admission.dispatch(env.order, env.submission, send, modification=True)
            send.assert_not_awaited()
            await env.dispatch_repo.prepare(env.order.id, env.request)
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await env.dispatch_repo.prepare(env.order.id, copy(env.request, account_checkpoint="f" * 64))
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await env.dispatch_repo.prepare(env.other.id, env.request)
            async with env.sessions() as session:
                await session.execute("UPDATE order_exposure_dispatch SET request_hash=:hash WHERE order_id=:id", {"hash": "0" * 64, "id": env.order.id})
            with pytest.raises(OptionDomainError, match="EXPOSURE_DISPATCH_CONFLICT"):
                await env.dispatch_repo.get(env.target, env.order.id)
    asyncio.run(scenario())
