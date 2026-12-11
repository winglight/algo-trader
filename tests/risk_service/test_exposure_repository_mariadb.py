"""Real InnoDB transaction tests, opt in with an isolated test database URL.

Never reads service configuration or production credentials. The database name
must start with ati_options_test. Each scenario owns a fresh random account.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest, utc_string
from ati_shared_sdk.common.options.exposure import AccountExposureClaim
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.risk_service.exposure_repository import AccountBudgetSnapshot, AccountScope, ExposureRepository, ExposureRequest

pytestmark = pytest.mark.integration


@asynccontextmanager
async def database():
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url:
        pytest.skip("ATI_OPTIONS_TEST_DB_URL is required for real MariaDB admission tests")
    parsed = urlparse(url)
    assert parsed.path.lstrip("/").startswith("ati_options_test"), "Use an isolated options test database"
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    scope = AccountScope(broker="ALPACA", environment="PAPER", account_id="test-" + str(uuid4()))
    now = [datetime(2026, 10, 5, 14, 0, 0, tzinfo=timezone.utc)]
    repository = ExposureRepository(sessions, clock=lambda: now[0])
    sql = (Path(__file__).resolve().parents[2] / "data/algo_trader.sql").read_text()
    try:
        async with sessions() as session:
            for suffix in ("ACCOUNT", "EXPOSURE"):
                block = sql.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END", 1)[0]
                block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                for statement in block.split(";"):
                    if statement.strip():
                        await session.execute(statement)
        await repository.install_snapshot(snapshot(scope, now[0]))
        yield repository, scope, now, sessions
    finally:
        async with sessions() as session:
            for table in ("account_exposure_limits", "risk_exposure_command", "risk_exposure_outbox", "account_exposure_claims", "account_exposure_budget"):
                await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": scope.key})
        await engine.dispose()


def snapshot(scope, now, **overrides):
    values = dict(account=scope, profile_id="profile", generation=7, snapshot_id="snapshot-1",
        checkpoint="checkpoint-1", as_of=now, free_bp_cash="100", cash_available="1000",
        open_risk_cash="0", max_open_risk_cash="100", bp_limit_cash="100", complete=True,
        unresolved_orders=0, unallocated_positions=0, all_order_writers_admission_version=1,
        options_enabled=True, global_halt=False)
    values.update(overrides)
    return AccountBudgetSnapshot(**values)


def request(scope, *, command=None, owner="OPTIONS", **overrides):
    values = dict(account=scope, profile_id="profile", expected_generation=7, command_id=command or str(uuid4()),
        owner_domain=owner, owner_id="round" if owner == "OPTIONS" else "legacy-order",
        order_payload_hash="a" * 64, required_bp_cash="70", required_cash="0", incremental_risk_cash="20",
        estimation_source="certified-estimate-1", snapshot_id="snapshot-1", account_checkpoint="checkpoint-1")
    values.update(overrides)
    return ExposureRequest(**values)


def test_options_compete_for_one_transactionally_locked_option_budget():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            results = await asyncio.gather(repo.reserve(request(scope)), repo.reserve(request(scope)), return_exceptions=True)
            assert sum(isinstance(result, dict) for result in results) == 1
            denied = next(result for result in results if isinstance(result, OptionDomainError))
            assert denied.code == "ACCOUNT_BP_EXCEEDED"
            async with sessions() as session:
                result = await session.execute("SELECT SUM(remaining_bp_cash) AS total FROM account_exposure_claims WHERE account_key=:key", {"key": scope.key})
                assert result.mappings().first()["total"] == 70
    asyncio.run(scenario())


def test_concurrent_same_command_returns_one_claim_and_one_outbox_event():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req = request(scope)
            results = await asyncio.gather(*(repo.reserve(req) for _ in range(8)))
            assert len({row["reservation_id"] for row in results}) == 1
            async with sessions() as session:
                result = await session.execute("SELECT COUNT(*) AS total FROM risk_exposure_outbox WHERE account_key=:key AND event_type='RESERVATION_HELD'", {"key": scope.key})
                assert result.mappings().first()["total"] == 1
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await repo.reserve(request(scope, command=req.command_id, required_bp_cash="71"))
    asyncio.run(scenario())


def test_unknown_committed_order_does_not_expire_or_release_after_restart():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            held = await repo.reserve(request(scope))
            committed = await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="group-1",
                order_payload_hash="a"*64, profile_id="profile", generation=7, protection_ready=True)
            assert committed["status"] == "COMMITTED" and committed["expires_at"] is None
            now[0] += timedelta(days=2)
            restarted = ExposureRepository(sessions, clock=lambda: now[0])
            await restarted.install_snapshot(snapshot(scope, now[0], snapshot_id="snapshot-2"))
            with pytest.raises(OptionDomainError, match="ACCOUNT_BP_EXCEEDED"):
                await restarted.reserve(request(scope, snapshot_id="snapshot-2"))
            with pytest.raises(OptionDomainError, match="EXPOSURE_UNRESOLVED"):
                await restarted.release(scope, held["reservation_id"], expected_version=2)
            actual = await restarted.get(scope, held["reservation_id"])
            assert actual["status"] == "COMMITTED" and actual["remaining_bp_cash"] == "70"
    asyncio.run(scenario())


def test_held_expiry_and_proven_flat_release_are_distinct():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            old = await repo.reserve(request(scope))
            now[0] += timedelta(seconds=31)
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="snapshot-2"))
            new = await repo.reserve(request(scope, snapshot_id="snapshot-2"))
            assert (await repo.get(scope, old["reservation_id"]))["status"] == "EXPIRED"
            committed = await repo.claim(scope, new["reservation_id"], expected_version=1, order_id="group-2",
                order_payload_hash="a"*64, profile_id="profile", generation=7, protection_ready=True)
            released = await repo.release(scope, new["reservation_id"], expected_version=committed["resource_version"],
                confirmed_no_exposure=True, orders_evidence_ref="terminal-flat-checkpoint")
            assert released["status"] == "RELEASED" and released["remaining_bp_cash"] == "0"
            assert released["release_evidence_ref"] == "terminal-flat-checkpoint"
    asyncio.run(scenario())


@pytest.mark.parametrize("overrides,code", [
    ({"global_halt": True}, "ACCOUNT_HALTED"),
    ({"all_order_writers_admission_version": 0}, "ADMISSION_WRITERS_INCOMPLETE"),
    ({"options_enabled": False}, "ACCOUNT_OPTIONS_DISABLED"),
    ({"cash_available": "0"}, "ACCOUNT_CASH_EXCEEDED"),
    ({"max_open_risk_cash": "10"}, "ACCOUNT_RISK_EXCEEDED"),
])
def test_unready_account_rejects_all_new_exposure(overrides, code):
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="snapshot-2", **overrides))
            with pytest.raises(OptionDomainError, match=code):
                await repo.reserve(request(scope, snapshot_id="snapshot-2", required_cash="1"))
            async with sessions() as session:
                result = await session.execute("SELECT COUNT(*) AS total FROM account_exposure_claims WHERE account_key=:key", {"key": scope.key})
                assert result.mappings().first()["total"] == 0
    asyncio.run(scenario())


def test_option_reservation_uses_funds_without_account_reconciliation():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="snapshot-2",
                complete=False, unresolved_orders=1, unallocated_positions=1))
            with pytest.raises(OptionDomainError, match="ACCOUNT_RECONCILIATION_REQUIRED"):
                await repo.reserve(request(scope, owner="LEGACY", snapshot_id="snapshot-2"))
            held = await repo.reserve(request(scope, snapshot_id="snapshot-2"))
            committed = await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="group-1",
                order_payload_hash="a"*64, profile_id="profile", generation=7, protection_ready=True)
            assert committed["status"] == "COMMITTED"
    asyncio.run(scenario())


def test_claim_rechecks_guardian_payload_generation_version_and_global_halt():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            held = await repo.reserve(request(scope))
            args = dict(expected_version=1, order_id="group-1", order_payload_hash="a"*64,
                        profile_id="profile", generation=7, protection_ready=True)
            for overrides, code in [({"expected_version": 2}, "VERSION_CONFLICT"),
                ({"order_payload_hash": "b"*64}, "CONTENT_HASH_CONFLICT"),
                ({"protection_ready": False}, "PROTECTION_NOT_READY")]:
                with pytest.raises(OptionDomainError, match=code):
                    await repo.claim(scope, held["reservation_id"], **{**args, **overrides})
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="halt", global_halt=True))
            with pytest.raises(OptionDomainError, match="ACCOUNT_HALTED"):
                await repo.claim(scope, held["reservation_id"], **args)
    asyncio.run(scenario())


def test_snapshot_and_account_scope_conflicts_do_not_overwrite_authority():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            with pytest.raises(OptionDomainError, match="CONTENT_HASH_CONFLICT"):
                await repo.install_snapshot(snapshot(scope, now[0], free_bp_cash="1000000"))
            held = await repo.reserve(request(scope, owner="LEGACY"))
            alien = AccountScope(broker="IBKR", environment="PAPER", account_id=scope.account_id)
            assert await repo.get(alien, held["reservation_id"]) is None
            result = await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="old-order",
                order_payload_hash="a"*64, profile_id="profile", generation=7)
            assert result["bound_legacy_order_id"] == "old-order" and result["bound_order_group_id"] is None
            repeat = await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="old-order",
                order_payload_hash="a"*64, profile_id="profile", generation=7)
            assert repeat == result
    asyncio.run(scenario())


def test_account_freshness_is_server_enforced():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            now[0] += timedelta(seconds=6)
            with pytest.raises(OptionDomainError, match="ACCOUNT_SNAPSHOT_STALE"):
                await repo.reserve(request(scope))
    asyncio.run(scenario())


def test_installer_and_runtime_use_identical_exposure_schema():
    root = Path(__file__).resolve().parents[3]
    def block(path):
        return path.read_text().split("-- ATI_OPTIONS_V9_EXPOSURE_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_EXPOSURE_END", 1)[0]
    assert block(root / "algo-trader/data/algo_trader.sql") == block(root / "algo-trader-ib/algo_trader.sql")


def test_checkpoint_reflection_frees_duplicate_bp_but_keeps_actual_risk():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            held = await repo.reserve(request(scope, incremental_risk_cash="90"))
            committed = await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="group-1",
                order_payload_hash="a"*64, profile_id="profile", generation=7, protection_ready=True)
            with pytest.raises(OptionDomainError, match="ACCOUNT_CHECKPOINT_CHANGED"):
                await repo.mark_reflected(scope, held["reservation_id"], expected_version=2,
                                         account_checkpoint="not-installed", evidence_ref="proof")
            now[0] += timedelta(seconds=1)
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="snapshot-2", checkpoint="checkpoint-2", free_bp_cash="30"))
            reflected = await repo.mark_reflected(scope, held["reservation_id"], expected_version=2,
                                                 account_checkpoint="checkpoint-2", evidence_ref="broker-matched-proof")
            assert reflected["remaining_bp_cash"] == "0" and reflected["held_risk_cash"] == "90"
            with pytest.raises(OptionDomainError, match="ACCOUNT_RISK_EXCEEDED"):
                await repo.reserve(request(scope, required_bp_cash="10", incremental_risk_cash="20",
                                           snapshot_id="snapshot-2", account_checkpoint="checkpoint-2"))
            next_claim = await repo.reserve(request(scope, required_bp_cash="10", incremental_risk_cash="5",
                                                   snapshot_id="snapshot-2", account_checkpoint="checkpoint-2"))
            assert next_claim["status"] == "HELD"
    asyncio.run(scenario())


def test_new_profile_cannot_create_a_second_budget_for_same_account():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            held = await repo.reserve(request(scope))
            await repo.claim(scope, held["reservation_id"], expected_version=1, order_id="group-1",
                order_payload_hash="a"*64, profile_id="profile", generation=7, protection_ready=True)
            await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="new-profile", profile_id="profile-2", generation=8))
            with pytest.raises(OptionDomainError, match="ACCOUNT_BP_EXCEEDED"):
                await repo.reserve(request(scope, snapshot_id="new-profile", profile_id="profile-2", expected_generation=8))
            assert (await repo.get(scope, held["reservation_id"]))["remaining_bp_cash"] == "70"
    asyncio.run(scenario())


def test_failure_before_outbox_commit_rolls_back_claim_and_reuses_same_command():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req = request(scope)
            original = repo._event
            async def fail(*args, **kwargs):
                raise RuntimeError("injected outbox failure")
            repo._event = fail
            with pytest.raises(RuntimeError, match="injected"):
                await repo.reserve(req)
            repo._event = original
            async with sessions() as session:
                result = await session.execute("SELECT COUNT(*) AS total FROM account_exposure_claims WHERE account_key=:key", {"key": scope.key})
                assert result.mappings().first()["total"] == 0
            assert (await repo.reserve(req))["status"] == "HELD"
    asyncio.run(scenario())


def test_active_claim_prevents_disabling_account_admission():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            await repo.reserve(request(scope))
            for overrides in ({"options_enabled": False}, {"all_order_writers_admission_version": 0}):
                with pytest.raises(OptionDomainError, match="ACTIVE_EXPOSURE_REQUIRES_ADMISSION"):
                    await repo.install_snapshot(snapshot(scope, now[0], snapshot_id="disabled", **overrides))
    asyncio.run(scenario())


def source_request(scope, now, **overrides):
    req = request(scope, owner="LEGACY", **overrides)
    source = AccountExposureClaim(execution_target=dict(broker=scope.broker, environment=scope.environment,
        account_id=scope.account_id, profile_id=req.profile_id, expected_generation=req.expected_generation),
        owner_domain=req.owner_domain, owner_id=req.owner_id, command_id=req.command_id, opening_or_reducing="OPENING",
        required_cash=req.required_cash, required_buying_power=req.required_bp_cash, incremental_max_loss_cash=req.incremental_risk_cash,
        contract_deltas=[dict(instrument_id="stock-SPY", asset_class="US_EQUITY", signed_quantity="1")],
        estimation_source=req.estimation_source, estimation_as_of=utc_string(now), broker_snapshot_id=req.snapshot_id,
        expires_at=utc_string(now+timedelta(seconds=5)))
    return ExposureRequest.model_validate({**req.model_dump(mode="json"), "source_claim":source.model_dump(mode="json")})


def test_original_generic_claim_is_retained_exactly_and_corruption_is_not_evidence():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req=source_request(scope,now[0],required_cash="0.000000000001")
            row=await repo.reserve(req)
            assert row["source_claim"]==req.source_claim.model_dump(mode="json")
            assert row["claim_hash"]==digest(row["source_claim"])
            assert (await repo.get(scope,row["reservation_id"]))["held_cash"]=="0.000000000001"
            async with sessions() as session:
                await session.execute("UPDATE account_exposure_claims SET held_cash=1 WHERE reservation_id=:id",{"id":row["reservation_id"]})
            with pytest.raises(OptionDomainError,match="EXPOSURE_CLAIM_CONFLICT"):
                await repo.get(scope,row["reservation_id"])
    asyncio.run(scenario())


@pytest.mark.parametrize("offset",[-1,5,6])
def test_source_estimate_future_or_expiry_rejects_before_budget_mutation(offset):
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req=source_request(scope,now[0])
            now[0]+=timedelta(seconds=offset)
            with pytest.raises(OptionDomainError,match="EXPOSURE_ESTIMATE_EXPIRED"):
                await repo.reserve(req)
            async with sessions() as session:
                row=await repo._row(session,"SELECT COUNT(*) AS n FROM account_exposure_claims WHERE account_key=:key",{"key":scope.key})
                assert row["n"]==0
    asyncio.run(scenario())


def test_public_command_is_single_atomic_receipt_and_replays_original_after_commit():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req=source_request(scope,now[0]);wire=req.model_dump(mode="json");calls=[]
            async def execute(bound):
                calls.append(True)
                row=await bound.reserve(req)
                return {"id":row["reservation_id"],"status":row["status"],"version":row["resource_version"]}
            receipts=await asyncio.gather(*(repo.public_command(scope,req.command_id,"RESERVE",wire,execute) for _ in range(8)))
            assert len(calls)==1 and all(r==receipts[0] for r in receipts)
            receipt=receipts[0]
            await repo.claim(scope,receipt["id"],expected_version=1,order_id="stock-order",order_payload_hash=req.order_payload_hash,
                profile_id=req.profile_id,generation=req.expected_generation)
            now[0]+=timedelta(minutes=10)
            assert await repo.command_receipt(scope,req.command_id,"RESERVE",wire)==receipt
            assert await repo.public_command(scope,req.command_id,"RESERVE",wire,execute)==receipt
            assert (await repo.get(scope,receipt["id"]))["status"]=="COMMITTED"
            assert len(calls)==1
            for operation,contents in (("CLAIM",wire),("RESERVE",{**wire,"required_cash":"1"})):
                with pytest.raises(OptionDomainError,match="IDEMPOTENCY_CONFLICT"):
                    await repo.public_command(scope,req.command_id,operation,contents,execute)
            async with sessions() as session:
                await session.execute("UPDATE risk_exposure_command SET receipt=:receipt WHERE account_key=:key",{"key":scope.key,"receipt":canonical_bytes({**receipt,"status":"RELEASED"}).decode()})
            with pytest.raises(OptionDomainError,match="EXPOSURE_RECEIPT_CONFLICT"):
                await repo.command_receipt(scope,req.command_id,"RESERVE",wire)
    asyncio.run(scenario())


def test_receipt_serialization_failure_rolls_back_claim_and_outbox_then_retry_can_succeed():
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            req=source_request(scope,now[0]);wire=req.model_dump(mode="json")
            async def invalid_receipt(bound):
                await bound.reserve(req)
                return {"invalid":object()}
            with pytest.raises((TypeError,ValueError)):
                await repo.public_command(scope,req.command_id,"RESERVE",wire,invalid_receipt)
            async with sessions() as session:
                for table in ("account_exposure_claims","risk_exposure_command"):
                    assert (await repo._row(session,f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key",{"key":scope.key}))["n"]==0
                assert (await repo._row(session,"SELECT COUNT(*) AS n FROM risk_exposure_outbox WHERE account_key=:key AND event_type='RESERVATION_HELD'",{"key":scope.key}))["n"]==0
            async def valid_receipt(bound):
                row=await bound.reserve(req)
                return {"id":row["reservation_id"],"status":row["status"]}
            assert (await repo.public_command(scope,req.command_id,"RESERVE",wire,valid_receipt))["status"]=="HELD"
    asyncio.run(scenario())



def test_user_settings_can_precede_admission_and_first_save_cas_is_serialized():
    """No policy, snapshot, connection or default amounts are needed to save."""
    from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
    from ati_shared_sdk.common.options.models import ExecutionTarget
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            async with sessions() as session:
                await session.execute('DELETE FROM account_exposure_budget WHERE account_key=:key', {'key':scope.key})
            target=ExecutionTarget(**scope.model_dump(),profile_id='new-profile',expected_generation=12)
            empty=await repo.account_limits(target)
            assert not empty.configured and empty.max_open_risk_cash is empty.bp_limit_cash is None
            assert not empty.budget_available
            def save(command):
                return repo.update_account_limits(AccountLimitsUpdate(context=target,command_id=command,
                    actor='verified-test-owner',expected_version=0,max_open_risk_cash='12000',bp_limit_cash='35000'))
            results=await asyncio.gather(save('initial-a'),save('initial-b'),return_exceptions=True)
            assert sum(isinstance(value,OptionDomainError) and value.code=='VERSION_CONFLICT' for value in results)==1
            saved=await repo.account_limits(target)
            assert saved.configured and saved.resource_version==1 and saved.max_open_risk_cash=='12000'
            async with sessions() as session:
                row=await repo._row(session,'SELECT * FROM account_exposure_budget WHERE account_key=:key',{'key':scope.key})
                assert not row['options_enabled'] and row['generation']==0
                assert row['admission_evidence'] is None
    asyncio.run(scenario())


def test_user_settings_survive_generation_and_override_old_policy_only_at_capacity():
    from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
    from ati_shared_sdk.common.options.models import ExecutionTarget
    async def scenario():
        async with database() as (repo, scope, now, sessions):
            target=ExecutionTarget(**scope.model_dump(),profile_id='new-profile',expected_generation=12)
            command=AccountLimitsUpdate(context=target,command_id='above-old-policy',actor='verified-test-owner',
                expected_version=0,max_open_risk_cash='500',bp_limit_cash='1000')
            async with sessions() as session:
                before=await repo._lock(session,scope.key)
            saved=await repo.update_account_limits(command)
            assert saved.max_open_risk_cash=='500' and saved.bp_limit_cash=='1000'
            assert not saved.budget_available and saved.open_risk_cash is None
            assert await repo.update_account_limits(command)==saved
            async with sessions() as session:
                after=await repo._lock(session,scope.key)
            assert {k:v for k,v in after.items() if k!='_limits'}=={k:v for k,v in before.items() if k!='_limits'}
            # A current runtime request consumes the new user risk bound even
            # though it exceeds the retained 100-cash policy ceiling.
            admitted=await repo.reserve(request(scope,required_bp_cash='0',incremental_risk_cash='200'))
            assert admitted['status']=='HELD'
            with pytest.raises(OptionDomainError) as error:
                await repo.reserve(request(scope,required_bp_cash='101',incremental_risk_cash='0'))
            assert error.value.code=='ACCOUNT_BP_EXCEEDED'  # actual broker BP=100
    asyncio.run(scenario())


def test_connection_metadata_does_not_partition_or_block_a_fresh_financial_budget():
    async def scenario():
        async with database() as (repo,scope,clock,sessions):
            await repo.install_snapshot(snapshot(scope,clock[0],snapshot_id='fresh-source',
                profile_id='reconnected-reader',generation=1))
            held=await repo.reserve(request(scope,profile_id='current-writer',expected_generation=91,
                snapshot_id='fresh-source'))
            committed=await repo.claim(scope,held['reservation_id'],expected_version=1,order_id='new-group',
                order_payload_hash='a'*64,profile_id='another-connection-label',generation=92,protection_ready=True)
            assert committed['status']=='COMMITTED'
            assert committed['generation']==91, 'Retained command evidence is never relabelled'
            assert committed['remaining_bp_cash']=='70'
    asyncio.run(scenario())
