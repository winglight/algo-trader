"""SDK -> Risk HTTP -> Account HTTP -> MariaDB; only broker facts are synthetic."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from ati_shared_sdk.common.options.account_client import AccountEvidenceSnapshot, OptionAccountClient
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.exposure import ExposureCommit, ExposureRelease, ExposureReserve
from ati_shared_sdk.common.options.exposure_client import ExposureClient
from src.account.options_service import OptionAccountEvidenceService
from src.risk_service.exposure_repository import AccountBudgetSnapshot, AccountScope, ExposureRepository
from src.risk_service.exposure_service import ExposureService
from tests.account.test_options_api_security import app_for as account_app
from tests.account.test_options_repository_mariadb import database as account_database, evidence, copy
from tests.risk_service.test_exposure_api_security import app_for, TOKENS

pytestmark = pytest.mark.integration


def budget(value, **updates):
    obs = value.observation
    target = obs.execution_target
    return AccountBudgetSnapshot(account=AccountScope(broker=target.broker, environment=target.environment, account_id=target.account_id),
        profile_id=target.profile_id, generation=target.expected_generation, snapshot_id=value.checkpoint,
        broker_snapshot_id=obs.snapshot_id, checkpoint=value.checkpoint, as_of=utc_datetime(obs.as_of),
        **dict(dict(free_bp_cash=obs.option_buying_power, cash_available=obs.cash_available, open_risk_cash="0", max_open_risk_cash="100",
            bp_limit_cash="100", complete=value.complete, unresolved_orders=0, unallocated_positions=0,
            all_order_writers_admission_version=1, options_enabled=True, global_halt=False), **updates))


def reserve_request(env, **updates):
    claim = dict(execution_target=env.target.model_dump(mode="json"), owner_domain="LEGACY", owner_id="strategy",
        command_id=str(uuid4()), opening_or_reducing="OPENING", required_cash="20.000000000001",
        required_buying_power="70", incremental_max_loss_cash="20.000000000001",
        contract_deltas=[dict(instrument_id="SPY", asset_class="US_EQUITY", signed_quantity="1")],
        estimation_source="certified-stock", estimation_as_of=utc_string(env.now[0]), broker_snapshot_id=env.value.observation.snapshot_id,
        expires_at=utc_string(env.now[0] + timedelta(seconds=30)))
    claim.update(updates)
    return ExposureReserve(claim=claim, account_checkpoint=env.value.checkpoint, order_payload_hash=digest("order"))


def commit(env, *, command=None, **updates):
    return ExposureCommit(**dict(dict(context=env.target, command_id=command or str(uuid4()), order_id="order-1",
        order_payload_hash=digest("order"), expected_version=1), **updates))


def release(env, **updates):
    return ExposureRelease(**dict(dict(context=env.target, command_id=str(uuid4()), expected_version=1,
        reason="cancel-before-dispatch", orders_evidence_ref=None), **updates))


@asynccontextmanager
async def environment(*, broker="ALPACA"):
    async with account_database(broker=broker) as (account, target, now, sessions):
        sql = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
        block = sql.split("-- ATI_OPTIONS_V9_EXPOSURE_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_EXPOSURE_END", 1)[0]
        async with sessions() as session:
            for stmt in block.split(";"):
                if stmt.strip(): await session.execute(stmt)
        args = evidence(target, now[0])
        value = AccountEvidenceSnapshot.model_validate(await account.record(*args))
        repo = ExposureRepository(sessions, clock=lambda: now[0])
        await repo.install_snapshot(budget(value))
        broker = SimpleNamespace(guard_target=AsyncMock())
        source = OptionAccountEvidenceService(account, broker=broker, orders=None)
        scope = budget(value).account
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=account_app(source)), base_url="http://account") as account_http:
                remote = OptionAccountClient("http://account", service_token=TOKENS["risk"], client=account_http)
                remote.snapshot = AsyncMock(wraps=remote.snapshot)
                service = ExposureService(repo, account=remote, certified_sources={"certified-stock": frozenset({"US_EQUITY"})})
                app = app_for(service)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://risk") as risk_http:
                    client = ExposureClient("http://risk", service_token=TOKENS["orders"], client=risk_http)
                    yield SimpleNamespace(account=account, repo=repo, scope=scope, target=target, now=now, sessions=sessions,
                        value=value, args=args, remote=remote, service=service, app=app, client=client)
        finally:
            async with sessions() as session:
                for table in ("risk_exposure_command", "risk_exposure_outbox", "account_exposure_claims", "account_exposure_budget"):
                    await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": scope.key})


async def counts(env):
    async with env.sessions() as session:
        result = {}
        for table in ("risk_exposure_command", "account_exposure_claims"):
            row = await session.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": env.scope.key})
            result[table] = row.mappings().first()["n"]
        return result


def test_concurrent_idempotency_restart_and_historical_receipts_do_not_renew_authority():
    async def scenario():
        async with environment() as env:
            request = reserve_request(env)
            held = await asyncio.gather(*(env.client.reserve(request) for _ in range(6)))
            assert all(item == held[0] for item in held)
            assert await counts(env) == {"risk_exposure_command": 1, "account_exposure_claims": 1}
            identifier = held[0].reservation_id
            cmd = commit(env)
            bound = await env.client.claim(identifier, cmd)
            assert bound.status == "COMMITTED" and bound.resource_version == 2
            assert bound.held_risk_cash == "20.000000000001" and bound.bound_legacy_order_id == "order-1"
            # A process restart and unavailable Account cannot overwrite a successful command receipt.
            restarted = ExposureService(ExposureRepository(env.sessions, clock=lambda: env.now[0]), account=None, certified_sources={})
            env.app.state.exposure_service = restarted
            env.now[0] += timedelta(days=1)
            assert await env.client.reserve(request) == held[0]
            assert await env.client.claim(identifier, cmd) == bound
            assert (await env.client.get(identifier, env.target)).status == "COMMITTED"
            with pytest.raises(OptionDomainError, match="EXPOSURE_UNRESOLVED"):
                await env.client.release(identifier, release(env, expected_version=2, orders_evidence_ref="caller-says-flat"))
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT") as error:
                await env.client.reserve(copy(request, order_payload_hash=digest("other-order")))
            assert error.value.status == 409
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await env.client.release(identifier, release(env, command_id=cmd.command_id))
            assert await counts(env) == {"risk_exposure_command": 2, "account_exposure_claims": 1}
    asyncio.run(scenario())


def test_distinct_commands_compete_for_one_budget_and_release_is_atomic_with_receipt():
    async def scenario():
        async with environment() as env:
            results = await asyncio.gather(*(env.client.reserve(reserve_request(env, owner_domain=owner)) for owner in ("LEGACY", "MANUAL")), return_exceptions=True)
            held = next(row for row in results if not isinstance(row, Exception))
            denied = next(row for row in results if isinstance(row, Exception))
            assert isinstance(denied, OptionDomainError) and denied.code == "ACCOUNT_BP_EXCEEDED"
            env.service.account = None
            cmd = release(env)
            released = await env.client.release(held.reservation_id, cmd)
            assert released.status == "RELEASED" and released.remaining_bp_cash == "0"
            assert await env.client.release(held.reservation_id, cmd) == released
            assert await counts(env) == {"risk_exposure_command": 2, "account_exposure_claims": 1}
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["uncertified", "unsupported-asset", "options", "reducing"])
def test_unsupported_admission_never_reads_account_or_reserves(case):
    async def scenario():
        async with environment() as env:
            change = {"uncertified": {"estimation_source": "browser-estimate"},
                "unsupported-asset": {"contract_deltas": [dict(instrument_id="BTC", asset_class="CRYPTO_SPOT", signed_quantity="1")]},
                "options": {"owner_domain": "OPTIONS"}, "reducing": {"opening_or_reducing": "REDUCING"}}[case]
            expected = "OPTIONS_PREPARATION_REQUIRED" if case == "options" else "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP" if case == "reducing" else "EXPOSURE_ESTIMATE_UNAVAILABLE"
            with pytest.raises(OptionDomainError, match=expected):
                await env.client.reserve(reserve_request(env, **change))
            env.remote.snapshot.assert_not_awaited()
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


@pytest.mark.parametrize("column", ["free_bp_cash", "cash_available"])
def test_installed_amounts_must_match_independent_account_exactly(column):
    async def scenario():
        async with environment() as env:
            async with env.sessions() as session:
                await session.execute(f"UPDATE account_exposure_budget SET {column}={column}+0.000000000001 WHERE account_key=:key", {"key": env.scope.key})
            with pytest.raises(OptionDomainError, match="ACCOUNT_BUDGET_EVIDENCE_MISMATCH"):
                await env.client.reserve(reserve_request(env))
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


async def next_checkpoint(env):
    obs, owned, caps = env.args
    env.value = AccountEvidenceSnapshot.model_validate(await env.account.record(obs, copy(owned, checkpoint="ownership-updated"), caps))
    await env.repo.install_snapshot(budget(env.value))


def test_same_broker_snapshot_new_account_checkpoint_invalidates_old_claim_but_accepts_new_decision():
    async def scenario():
        async with environment() as env:
            old = reserve_request(env)
            held = await env.client.reserve(old)
            await next_checkpoint(env)
            assert env.value.observation.snapshot_id == old.claim.broker_snapshot_id
            assert env.value.checkpoint != old.account_checkpoint
            with pytest.raises(OptionDomainError, match="ACCOUNT_CHECKPOINT_CHANGED") as caught:
                await env.client.claim(held.reservation_id, commit(env))
            assert caught.value.status == 409
            assert (await env.client.get(held.reservation_id, env.target)).status == "HELD"
            await env.client.release(held.reservation_id, release(env))
            assert (await env.client.reserve(reserve_request(env))).account_checkpoint == env.value.checkpoint
    asyncio.run(scenario())


def test_proof_is_rechecked_inside_account_lock_after_budget_changes():
    async def scenario():
        async with environment() as env:
            original = env.repo.public_command
            async def race(*args):
                await next_checkpoint(env)
                return await original(*args)
            env.repo.public_command = race
            with pytest.raises(OptionDomainError, match="ACCOUNT_CHECKPOINT_CHANGED"):
                await env.client.reserve(reserve_request(env))
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


def test_short_estimate_lifetime_limits_held_expiry_and_cannot_be_claimed():
    async def scenario():
        async with environment() as env:
            request = reserve_request(env, expires_at=utc_string(env.now[0] + timedelta(seconds=2)))
            held = await env.client.reserve(request)
            assert held.expires_at == request.claim.expires_at
            env.now[0] += timedelta(seconds=2)
            with pytest.raises(OptionDomainError, match="RESERVATION_EXPIRED") as caught:
                await env.client.claim(held.reservation_id, commit(env))
            assert caught.value.status == 409
            assert await counts(env) == {"risk_exposure_command": 1, "account_exposure_claims": 1}
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["stale", "denied", "wrong-checkpoint", "wrong-snapshot"])
def test_unready_or_mismatched_independent_proof_never_reserves(case):
    async def scenario():
        async with environment() as env:
            request = reserve_request(env)
            if case == "stale": env.now[0] += timedelta(seconds=6)
            if case == "denied":
                obs, owned, caps = env.args
                await env.account.record(obs, owned, copy(caps, approval_status="DENIED", permitted_structures=[]))
            if case == "wrong-checkpoint": request = copy(request, account_checkpoint="f" * 64)
            if case == "wrong-snapshot": request = copy(request, claim=copy(request.claim, broker_snapshot_id="unknown").model_dump(mode="json"))
            expected = "ACCOUNT_SNAPSHOT_STALE" if case == "stale" else "ACCOUNT_RECONCILIATION_REQUIRED" if case == "denied" else "ACCOUNT_CHECKPOINT_CHANGED"
            with pytest.raises(OptionDomainError, match=expected):
                await env.client.reserve(request)
            assert not any((await counts(env)).values())
    asyncio.run(scenario())


def test_reservation_context_and_exact_payload_remain_bound():
    async def scenario():
        async with environment() as env:
            held = await env.client.reserve(reserve_request(env))
            for changed, code in [(dict(profile_id="another"), "EXECUTION_TARGET_CHANGED"), (dict(expected_generation=2), "EXECUTION_TARGET_CHANGED"), (dict(account_id="another"), "RESERVATION_NOT_FOUND")]:
                with pytest.raises(OptionDomainError, match=code):
                    await env.client.get(held.reservation_id, copy(env.target, **changed))
            for changes, code in [(dict(order_payload_hash=digest("different")), "CONTENT_HASH_CONFLICT"), (dict(expected_version=2), "VERSION_CONFLICT")]:
                with pytest.raises(OptionDomainError, match=code) as caught:
                    await env.client.claim(held.reservation_id, commit(env, **changes))
                assert caught.value.status == 409
            assert await counts(env) == {"risk_exposure_command": 1, "account_exposure_claims": 1}
    asyncio.run(scenario())
