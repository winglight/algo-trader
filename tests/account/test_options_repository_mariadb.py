"""Real Account transactions against an explicitly isolated MariaDB database."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from ati_shared_sdk.common.options.account_evidence import (
    BrokerAccountObservation, BrokerPositionEvidence, LifecycleEvidence, OptionAccountCapabilities,
    OrdersOwnershipEvidence, OwnedLotEvidence, account_key,
)
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import CanonicalContract, ExecutionTarget
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.account.options_repository import OptionAccountRepository

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


def copy(model, **values):
    return type(model).model_validate({**model.model_dump(mode="json"), **values})


def evidence(target, now, *, events=None):
    contract = dict(contract_id="opt_" + "0" * 64, underlying="SPY", expiry="2026-10-16", right="C", strike="600", currency="USD",
        multiplier=100, exercise_style="AMERICAN", settlement="PHYSICAL", deliverable_id="STANDARD_100_SHARES")
    contract["contract_id"] = "opt_" + content_hash("CanonicalContract", contract)
    position = BrokerPositionEvidence(contract=CanonicalContract.model_validate(contract), broker_binding_id="binding",
        broker_position_ref="position", signed_contracts=2, cost_basis_cash="480.000000000002", cost_basis_unit="CASH_TOTAL",
        average_premium_per_unit=None, deliverable_hash=digest("standard"), raw_cost_ref="raw-position",
        broker_as_of=utc_string(now), received_at=utc_string(now))
    observed = BrokerAccountObservation(execution_target=target, snapshot_id="snapshot-1", as_of=utc_string(now), received_at=utc_string(now),
        currency="USD", equity_cash="10000.000000000001", cash_available="9000", option_buying_power="8000.123456789012",
        raw_broker_buying_power={"options_buying_power": "8000.123456789012"}, bp_semantics="OPTIONS_BUYING_POWER",
        source_checkpoint="broker-1", positions=[position], unresolved_positions=[], open_order_refs=[], unowned_order_refs=[], lifecycle_events=events or [],
        positions_complete=True, orders_complete=True, executions_complete=True, lifecycle_complete=True, quality_reasons=[])
    owned = OrdersOwnershipEvidence(execution_target=target, checkpoint="orders-1", as_of=utc_string(now), complete=True,
        lots=[OwnedLotEvidence(lot_id="lot", basket_id="basket", round_id="round", contract_id=contract["contract_id"],
            signed_remaining_contracts=2, source_ref="order-fill")], allocated_lifecycle_refs=[], unresolved_order_refs=[])
    capabilities = OptionAccountCapabilities(execution_target=target, approval_status="ALLOWED", approval_level="3",
        permitted_structures=["LONG_CALL"], trading_entitlement="ALLOWED", data_entitlement="ALLOWED", lifecycle_support="SUPPORTED",
        bp_semantics="OPTIONS_BUYING_POWER", snapshot_at=utc_string(now), valid_until=utc_string(now + timedelta(seconds=60)),
        source_ref="permission-1", readiness_reasons=[])
    return observed, owned, capabilities


@asynccontextmanager
async def database(*, broker="ALPACA"):
    url = os.getenv("ATI_OPTIONS_TEST_DB_URL")
    if not url:
        pytest.skip("ATI_OPTIONS_TEST_DB_URL required; no service database fallback")
    assert urlparse(url).path.lstrip("/").startswith("ati_options_test")
    engine = create_async_engine(DatabaseSettings(url))
    sessions = engine.session_factory()
    target = ExecutionTarget(account_id="test-" + str(uuid4()), broker=broker, environment="PAPER", profile_id="profile", expected_generation=1)
    now = [utc_datetime("2026-10-05T14:00:00Z")]
    repository = OptionAccountRepository(sessions, clock=lambda: now[0])
    source = (ROOT / "data/algo_trader.sql").read_text()
    sql = "\n".join(source.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END", 1)[0]
        for suffix in ("ACCOUNT", "LIFECYCLE_EVIDENCE"))
    sql = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    installed = False
    try:
        async with sessions() as session:
            for statement in sql.split(";"):
                if statement.strip():
                    await session.execute(statement)
        installed = True
        yield repository, target, now, sessions
    finally:
        try:
            if installed:
                async with sessions() as session:
                    for table in ("broker_option_lifecycle_revision", "broker_option_lifecycle_account", "broker_option_flex_day", "broker_option_flex_revision", "broker_option_flex_statement", "broker_option_flex_account", "broker_option_flex_request", "broker_option_lifecycle_evidence", "option_account_outbox", "option_account_fee", "option_account_lifecycle", "option_account_snapshot", "option_account_broker_observation", "option_account_cursor"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": account_key(target)})
        finally:
            await engine.dispose()


def test_fresh_financial_observations_survive_connection_counter_resets():
    async def scenario():
        async with database() as (repo, original, now, sessions):
            await repo.record(*evidence(original, now[0]))
            current = copy(original, expected_generation=92, profile_id='new-native-profile')
            now[0] += timedelta(seconds=1)
            live = await repo.record(*evidence(current, now[0]))
            assert await repo.latest(original) == live
            assert await repo.by_checkpoint(original, live['checkpoint']) == live
            now[0] += timedelta(seconds=1)
            observation, ownership, capabilities = evidence(original, now[0])
            latest = await repo.record(copy(observation,snapshot_id='reset-session-observation'), ownership, capabilities)
            assert latest['account_sequence'] == live['account_sequence']+1
            assert latest['observation']['execution_target'] == original.model_dump(mode='json')
            assert await repo.latest(current) == latest
            assert await repo.latest(original) == latest
            assert await repo.latest(current, checkpoint=live['checkpoint']) == live
            assert await repo.latest(original, checkpoint=latest['checkpoint']) == latest
            assert await repo.latest(current, exact_context=True) == live
            assert await repo.latest(original, exact_context=True) == latest
            old = evidence(current, now[0]-timedelta(seconds=1))
            # Exact retries remain immutable; changing old source evidence is stale.
            with pytest.raises(OptionDomainError, match='ACCOUNT_SNAPSHOT_STALE'):
                await repo.record(copy(old[0],snapshot_id='late-old-source'),old[1],old[2])
    asyncio.run(scenario())


def test_concurrent_same_snapshot_one_checkpoint_outbox_and_exact_decimal_after_restart():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            args = evidence(target, now[0])
            notifications = []
            class Signals:
                async def notify(self, topic, key):
                    # A separate DB connection must already see the effect.
                    value = await repo.latest(target)
                    notifications.append((topic, key, value['account_sequence']))
            repo.signals = Signals()
            results = await asyncio.gather(*(repo.record(*args) for _ in range(6)))
            assert {r["account_sequence"] for r in results} == {1}
            assert len({r["checkpoint"] for r in results}) == 1
            assert results[0]["complete"]
            assert notifications == [('options.account', account_key(target), 1)]
            with pytest.raises(RuntimeError, match='rollback notification'):
                async with sessions() as session:
                    await repo._event(session, account_key(target), results[0]['checkpoint'], {'test': 'rollback'})
                    raise RuntimeError('rollback notification')
            assert len(notifications) == 1
            restarted = OptionAccountRepository(sessions, clock=lambda: now[0])
            assert await restarted.latest(target) == results[0]
            async with sessions() as session:
                result = await session.execute("SELECT option_buying_power,equity_cash FROM option_account_snapshot WHERE account_key=:key", {"key": account_key(target)})
                row = result.mappings().first()
                assert str(row["option_buying_power"]) == "8000.123456789012"
                assert str(row["equity_cash"]) == "10000.000000000001"
                count = await session.execute("SELECT COUNT(*) AS n FROM option_account_outbox WHERE account_key=:key", {"key": account_key(target)})
                assert count.mappings().first()["n"] == 1
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await repo.record(copy(args[0], cash_available="8999"), *args[1:])
    asyncio.run(scenario())


def activity(observation, **values):
    payload = dict(source="broker-activities", activity_id="assign-1", revision=1, kind="ASSIGNMENT",
        contract_id=observation.positions[0].contract.contract_id, signed_option_contracts_delta=1,
        underlying="SPY", delivered_shares=-100, cash_delta="60000", currency="USD", effective_at=observation.as_of,
        correction_of_revision=None, raw_ref="raw-activity-1")
    payload.update(values)
    return LifecycleEvidence(**payload)


def test_same_broker_snapshot_allows_new_ownership_without_changing_raw_broker_evidence():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            first = await repo.record(obs, owned, caps)
            changed = copy(owned, checkpoint="orders-2", complete=False, unresolved_order_refs=["late-execution"],
                           quality_reasons=["ORDER_EVENTS_UNRESOLVED"])
            second = await repo.record(obs, changed, caps)
            assert second["account_sequence"] == 2 and not second["complete"]
            assert second["observation"] == first["observation"]
            assert await repo.record(obs, changed, caps) == second
            assert await repo.by_checkpoint(target, first["checkpoint"]) == first
            async with sessions() as session:
                originals = await session.execute("SELECT payload FROM option_account_broker_observation WHERE account_key=:key", {"key": account_key(target)})
                originals = list(originals.mappings().all())
                assert len(originals) == 1 and repo._payload(originals[0]["payload"]) == obs.model_dump(mode="json")
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await repo.record(copy(obs, cash_available="9001"), changed, caps)
            assert (await repo.latest(target))["account_sequence"] == 2
    asyncio.run(scenario())


def test_pre_upgrade_checkpoint_and_exact_replay_remain_readable_but_are_not_reinterpreted():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            args = evidence(target, now[0])
            first = await repo.record(*args)
            # Earlier installer retained only the enriched account collection.
            async with sessions() as session:
                await session.execute("DELETE FROM option_account_broker_observation WHERE account_key=:key", {"key": account_key(target)})
                await session.execute("UPDATE option_account_snapshot SET snapshot_id=:id WHERE account_key=:key",
                    {"id": args[0].snapshot_id, "key": account_key(target)})
            assert await repo.record(*args) == first
            assert await repo.by_checkpoint(target, first["checkpoint"]) == first
            with pytest.raises(OptionDomainError, match="IDEMPOTENCY_CONFLICT"):
                await repo.record(args[0], copy(args[1], checkpoint="other"), args[2])
            assert (await repo.record(copy(args[0], snapshot_id="fresh"), args[1], args[2]))["account_sequence"] == 2
    asyncio.run(scenario())


def test_assignment_retained_on_empty_pages_and_profile_switch_then_explicitly_owned():
    from src.account.options_projection import RunnerAccountEvidence
    from tests.market_data.options_quotes_fixture import market_environment
    from tests.orders.test_options_groups_mariadb import inputs
    async def scenario():
        async with database() as (repo, target, now, sessions):
            now[0] = datetime.now(timezone.utc)
            spec, _ = inputs(target)
            spec = copy(spec, bindings=[copy(item, provider_contract_id=str(uuid4())).model_dump(mode="json") for item in spec.bindings])
            tokens = {"risk": "r" * 32, "account": "a" * 32, "orders": "o" * 32}
            async with market_environment(spec, tokens, lifecycle_sessions=sessions) as market:
                leg = spec.legs[0]
                binding = next(item for item in spec.bindings if item.contract_id == leg.contract.contract_id)
                market.native.actual[leg.leg_id] = 2
                identity = "20261005140000000::" + str(uuid4())
                market.native.lifecycle_records = [
                    dict(id=identity, activity_type="OPASN", date="2026-10-05", symbol=binding.local_symbol,
                        qty="1", net_amount="0", status="executed"),
                    dict(id=identity, activity_type="OPTRD", date="2026-10-05", symbol=leg.contract.underlying,
                        qty="-100", net_amount="60000", status="executed")]
                obs = await RunnerAccountEvidence(market.account_runner).option_account_observation(target)
                assert len(obs.lifecycle_events) == 1 and not obs.lifecycle_complete
                event = obs.lifecycle_events[0]
                assert event.effective_at is None and event.effective_date == "2026-10-05"
                assert event.cash_delta == "60000" and event.delivered_shares == -100
                async with sessions() as session:
                    raw = (await session.execute("SELECT raw_payload FROM broker_option_lifecycle_evidence WHERE account_key=:key AND raw_hash=:hash",
                        {"key": account_key(target), "hash": event.raw_ref})).mappings().first()["raw_payload"]
                    assert b'"OPASN"' in raw and b'"OPTRD"' in raw
                # Retain the existing scenario's explicit source-completeness
                # fixture; native acquisition itself never certifies it.
                obs = copy(obs, executions_complete=True, lifecycle_complete=True, quality_reasons=[])
                now[0] = datetime.now(timezone.utc)
            # Collect the independent ownership fixture after native activity
            # acquisition, matching Account's actual collection order. Do not
            # expire it while constructing the HTTP/native test environment.
            _, owned, caps = evidence(target, now[0])
            owned = copy(owned, lots=[copy(owned.lots[0], contract_id=leg.contract.contract_id).model_dump(mode="json")])
            first = await repo.record(obs, owned, caps)
            assert not first["complete"] and first["unallocated_lifecycle"] == [event.revision_ref]
            changed = copy(target, profile_id="another-profile", expected_generation=2)
            second_obs = copy(obs, execution_target=changed, snapshot_id="snapshot-2", lifecycle_events=[])
            second_owned = copy(owned, execution_target=changed)
            second_caps = copy(caps, execution_target=changed)
            second = await repo.record(second_obs, second_owned, second_caps)
            assert second["account_sequence"] == 2
            assert second["unallocated_lifecycle"] == [event.revision_ref]
            assert second["observation"]["positions"][0]["signed_contracts"] == 2
            assert await repo.latest(target) == second
            page = await repo.lifecycle_events(changed)
            assert len(page["events"]) == 1 and page["source_complete"]
            assert page["events"][0]["event"]["delivered_shares"] == -100
            final = await repo.record(copy(second_obs, snapshot_id="snapshot-3"),
                copy(second_owned, allocated_lifecycle_refs=[event.revision_ref]), second_caps)
            assert final["complete"], final['blocking_reasons']
    asyncio.run(scenario())


def test_revision_financial_conflicts_rollback_and_correction_needs_new_ownership():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            event = activity(obs)
            first = await repo.record(copy(obs, lifecycle_events=[event]), copy(owned, allocated_lifecycle_refs=[event.revision_ref]), caps)
            assert first["complete"]
            with pytest.raises(OptionDomainError, match="LIFECYCLE_REVISION_CONFLICT"):
                await repo.record(copy(obs, snapshot_id="conflict", lifecycle_events=[copy(event, cash_delta="59999")]), owned, caps)
            assert (await repo.latest(target))["account_sequence"] == 1
            revised = copy(event, revision=2, cash_delta="59999", correction_of_revision=1, raw_ref="raw-2")
            second = await repo.record(copy(obs, snapshot_id="snapshot-2", lifecycle_events=[revised]),
                copy(owned, allocated_lifecycle_refs=[event.revision_ref]), caps)
            assert second["unallocated_lifecycle"] == [revised.revision_ref]
            page1 = await repo.lifecycle_events(target, limit=1)
            page2 = await repo.lifecycle_events(target, after_cursor=page1["next_cursor"], limit=1)
            assert page1["has_more"] and not page2["has_more"]
            assert [p["events"][0]["event"]["revision"] for p in (page1, page2)] == [1, 2]
    asyncio.run(scenario())


def test_outbox_failure_rolls_back_snapshot_and_lifecycle(monkeypatch):
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            async def fail(*args):
                raise RuntimeError("injected outbox failure")
            monkeypatch.setattr(repo, "_event", fail)
            with pytest.raises(RuntimeError, match="injected"):
                await repo.record(copy(obs, lifecycle_events=[activity(obs)]), owned, caps)
            async with sessions() as session:
                for table in ("option_account_cursor", "option_account_snapshot", "option_account_lifecycle", "option_account_broker_observation"):
                    result = await session.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE account_key=:key", {"key": account_key(target)})
                    assert result.mappings().first()["n"] == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("field,code", [("positions_complete", "POSITIONS_INCOMPLETE"),
    ("orders_complete", "ORDERS_INCOMPLETE")])
def test_incomplete_source_is_durable_blocking_evidence(field, code):
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            result = await repo.record(copy(obs, **{field: False}), owned, caps)
            assert not result["complete"] and code in result["blocking_reasons"]
    asyncio.run(scenario())


def test_unknown_permission_or_activity_support_never_looks_like_empty_success():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            caps = copy(caps, approval_status="UNKNOWN", permitted_structures=[], lifecycle_support="UNSUPPORTED")
            result = await repo.record(obs, owned, caps)
            assert result['capabilities']['approval_status']=='UNKNOWN'
            assert result['complete'], 'Financial observations do not grant native option trading permissions'
            with pytest.raises(OptionDomainError, match="LIFECYCLE_CAPABILITY_UNAVAILABLE"):
                await repo.lifecycle_events(target)
    asyncio.run(scenario())


def test_stale_evidence_remains_auditable_but_cannot_admit_entry():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            recorded = await repo.record(obs, owned, caps)
            now[0] += timedelta(seconds=6)
            with pytest.raises(OptionDomainError, match="ACCOUNT_SNAPSHOT_STALE"):
                await repo.latest(target)
            assert await repo.by_checkpoint(target, recorded["checkpoint"]) == recorded
            other = copy(target, account_id="other-account")
            assert await repo.by_checkpoint(other, recorded["checkpoint"]) is None
            assert not (await repo.record(copy(obs, snapshot_id="stale"), owned, caps))["complete"]
    asyncio.run(scenario())


def test_installer_schema_matches_account_authority():
    def block(path):
        return path.read_text().split("-- ATI_OPTIONS_V9_ACCOUNT_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_ACCOUNT_END", 1)[0]
    assert block(ROOT / "data/algo_trader.sql") == block(ROOT.parent / "algo-trader-ib/algo_trader.sql")


def test_out_of_order_lifecycle_revision_is_retained_and_blocks_until_predecessor_arrives():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            first = activity(obs)
            corrected = copy(first, revision=2, correction_of_revision=1, raw_ref="raw-2", cash_delta="59999")
            owned = copy(owned, allocated_lifecycle_refs=[corrected.revision_ref])
            result = await repo.record(copy(obs, lifecycle_events=[corrected]), owned, caps)
            assert "LIFECYCLE_LINEAGE_UNRESOLVED" in result["blocking_reasons"]
            assert (await repo.lifecycle_events(target))["events"][0]["event"]["revision"] == 2
            resolved = await repo.record(copy(obs, snapshot_id="snapshot-2", lifecycle_events=[first]), owned, caps)
            assert resolved["complete"]
            assert resolved["observation"]["lifecycle_events"][0]["revision"] == 2
    asyncio.run(scenario())


def test_old_position_cannot_be_refreshed_by_relabeling_account_timestamp():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            old = copy(obs.positions[0], broker_as_of=utc_string(now[0] - timedelta(seconds=10)))
            result = await repo.record(copy(obs, positions=[old]), owned, caps)
            assert "POSITION_SNAPSHOT_STALE" in result["blocking_reasons"]
            with pytest.raises(OptionDomainError, match="POSITION_SNAPSHOT_STALE"):
                await repo.latest(target)
    asyncio.run(scenario())


def test_unsupported_contract_preserves_raw_evidence_and_blocks_entry():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            unresolved = dict(broker_position_ref="adjusted-position", provider_contract_id="adjusted-contract",
                asset_type="OPT", signed_quantity="-1", raw_ref="broker-raw-42", raw_payload_hash="a"*64,
                reason_codes=["UNSUPPORTED_DELIVERABLE"])
            result = await repo.record(copy(obs, unresolved_positions=[unresolved]), owned, caps)
            assert "UNRESOLVED_POSITION_IDENTITY" in result["blocking_reasons"]
            assert result["observation"]["unresolved_positions"] == [unresolved]
    asyncio.run(scenario())


def test_http_refresh_collects_separate_ports_persists_and_reads_same_checkpoint():
    from fastapi import FastAPI
    import httpx
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from src.account.options_service import OptionAccountEvidenceService
    from src.account.routes.options import router, option_error_response

    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            class Broker:
                async def guard_target(self, requested):
                    if requested != target:
                        raise OptionDomainError("EXECUTION_TARGET_CHANGED", "Fixture target changed")
                async def option_account_observation(self, requested):
                    return obs
                async def option_account_capabilities(self, requested):
                    return caps
            class Orders:
                async def option_ownership(self, requested):
                    return owned
            app = FastAPI()
            app.state.option_account_service = OptionAccountEvidenceService(repo, broker=Broker(), orders=Orders())
            app.state.options_service_auth = OptionServiceAuth({"risk": "r" * 32})
            app.add_exception_handler(OptionDomainError, option_error_response)
            app.include_router(router)
            query = {**target.model_dump(), "execution_target": account_key(target)}
            base = f"/internal/options/v1/accounts/{target.account_id}"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                    headers={"authorization": "Bearer " + "r" * 32}) as client:
                response = await client.post(base + "/snapshots", json={"context": target.model_dump(), "max_age_ms": 5000,
                    "refresh": True, "include_positions": True, "include_open_orders": True})
                assert response.status_code == 200, response.text
                snapshot = response.json()
                assert snapshot["complete"] and snapshot["account_sequence"] == 1
                assert snapshot == await repo.latest(target)
                positions = await client.get(base + "/positions", params=query)
                assert positions.status_code == 200, positions.text
                position = positions.json()["positions"][0]
                assert position["contract"]["contract_id"] == obs.positions[0].contract.contract_id
                assert position["ownership_refs"][0]["source_ref"] == "order-fill"
                assert position["cost_basis_cash"] == "480.000000000002"
                assert positions.json()["checkpoint"] == snapshot["checkpoint"]
                historical = await client.get(base + "/reconciliations/" + snapshot["checkpoint"], params=query)
                assert historical.status_code == 404
                assert await repo.by_checkpoint(target, snapshot["checkpoint"]) == snapshot
                capability = await client.get(base + "/capabilities", params=query)
                assert capability.status_code == 200 and capability.json() == caps.model_dump(mode="json")
                unknown = await client.get(base + "/reconciliations/" + "0" * 64, params=query)
                assert unknown.status_code == 404
                activities = await client.get(base + "/lifecycle-events", params=query)
                assert activities.status_code == 200 and activities.json()["source_complete"]
                second_contract = {**obs.positions[0].contract.model_dump(), "strike": "605"}
                second_contract["contract_id"] = "opt_" + content_hash("CanonicalContract", second_contract)
                second_position = copy(obs.positions[0], contract=second_contract, broker_position_ref="position-2", broker_binding_id="binding-2")
                obs = copy(obs, snapshot_id="snapshot-2", positions=[obs.positions[0], second_position])
                owned = copy(owned, lots=[owned.lots[0], copy(owned.lots[0], lot_id="lot-2", basket_id="basket-2", contract_id=second_contract["contract_id"])])
                assert (await client.post(base + "/snapshots", json={"context": target.model_dump(), "max_age_ms": 5000,
                    "refresh": True, "include_positions": True, "include_open_orders": True})).status_code == 200
                page1 = (await client.get(base + "/positions", params={**query, "limit": 1})).json()
                page2 = (await client.get(base + "/positions", params={**query, "limit": 1, "cursor": page1["next_cursor"]})).json()
                assert len(page1["positions"]) == len(page2["positions"]) == 1
                assert page1["positions"][0]["contract"] != page2["positions"][0]["contract"]
                assert page2["next_cursor"] is None
                bad_cursor = await client.get(base + "/positions", params={**query, "cursor": page1["next_cursor"], "basket_id": "basket-2"})
                assert bad_cursor.status_code == 409
                now[0] += timedelta(seconds=6)
                stale = await client.get(base + "/positions", params=query)
                assert stale.status_code == 409 and stale.json()["error"]["code"] == "ACCOUNT_SNAPSHOT_STALE"
                assert await repo.by_checkpoint(target, snapshot["checkpoint"]) == snapshot
    asyncio.run(scenario())


def test_scope_change_during_collection_never_commits_foreign_evidence():
    from src.account.options_service import OptionAccountEvidenceService
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            class Broker:
                checks = 0
                async def guard_target(self, requested):
                    self.checks += 1
                    if self.checks > 1:
                        raise OptionDomainError("EXECUTION_TARGET_CHANGED", "Fixture connection switched")
                async def option_account_observation(self, requested):
                    return obs
                async def option_account_capabilities(self, requested):
                    return caps
            class Orders:
                async def option_ownership(self, requested):
                    return owned
            service = OptionAccountEvidenceService(repo, broker=Broker(), orders=Orders())
            with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
                await service.snapshot(target, refresh=True)
            with pytest.raises(OptionDomainError, match="ACCOUNT_SNAPSHOT_NOT_OBSERVED"):
                await repo.latest(target)
    asyncio.run(scenario())


def test_archived_lifecycle_and_ownership_survive_reconnect_without_relabelling_sources():
    async def scenario():
        async with database() as (repo, target, now, sessions):
            obs, owned, caps = evidence(target, now[0])
            event=activity(obs)
            first=await repo.record(copy(obs,lifecycle_events=[event.model_dump(mode='json')]),owned,caps)
            assert first['unallocated_lifecycle']==[event.revision_ref]
            changed=copy(target,profile_id='new-profile',expected_generation=1)
            now[0]+=timedelta(seconds=1)
            observation,ownership,capabilities=evidence(changed,now[0])
            second=await repo.record(copy(observation,snapshot_id='reconnected-source'),ownership,capabilities)
            assert second['unallocated_lifecycle']==[event.revision_ref]
            assert await repo.latest(target)==second
            assert await repo.by_checkpoint(changed,first['checkpoint'])==first
            page=await repo.lifecycle_events(changed)
            assert page['events'][0]['event']['delivered_shares']==-100
    asyncio.run(scenario())


def test_scoped_cached_read_does_not_renew_an_older_generation_clock():
    async def scenario():
        async with database() as (repo, original, now, sessions):
            first = await repo.record(*evidence(original, now[0]))
            current = copy(original, expected_generation=2)
            now[0] += timedelta(seconds=6)
            head = await repo.record(*evidence(current, now[0]))
            assert await repo.latest(original) == head  # Financial reporting remains account scoped.
            assert await repo.latest(current, exact_context=True) == head
            with pytest.raises(OptionDomainError, match='ACCOUNT_SNAPSHOT_STALE'):
                await repo.latest(original, exact_context=True)
            assert first['observation']['as_of'] != head['observation']['as_of']
    asyncio.run(scenario())
