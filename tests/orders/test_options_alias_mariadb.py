"""Cross-source identity tests on real MariaDB; all broker facts are synthetic."""

import asyncio

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.models import ExecutionTarget
from uuid import uuid4
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_store import row
from tests.orders.test_options_groups_mariadb import database, inputs, prepare, rehash, lots
from tests.orders.test_options_inbox_mariadb import execution, correlation

pytestmark = pytest.mark.integration
IDS = [f"00000000-0000-4000-8000-{value:012d}" for value in range(8)]
EXEC = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def bound_inputs(target, suffix="main"):
    spec, command = inputs(target, suffix)
    wire = spec.model_dump(mode="json")
    for index, binding in enumerate(wire["bindings"]): binding["provider_contract_id"] = IDS[index + 3]
    spec = OptionExecutionSpec.model_validate(wire)
    wire = command.model_dump(mode="json")
    wire["bindings"] = spec.model_dump(mode="json")["bindings"]
    wire["order_group"]["plan_hash"] = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
    return spec, rehash(wire)


def fact(target, command, source, **changes):
    return execution(target, command, correlation=correlation(target, command, native=IDS[1], namespace="ALPACA_ORDER_UUID"),
        broker_execution_id=EXEC if source == "ALPACA_TRADE_UPDATES" else "20261005140000::" + EXEC,
        native_evidence=dict(source=source, order_id=IDS[1], native_contract_id=IDS[3], local_symbol=command.bindings[0].local_symbol,
            provider_id=target.broker, order_namespace="ALPACA_ORDER_UUID", match_candidate=EXEC), **changes)


async def receive(inbox, target, value):
    source = value["native_evidence"]["source"] if value.get("native_evidence") else "ALPACA_TRADE_UPDATES"
    raw = await inbox.receive(target, source=source, raw_payload=b'{"fixture":"original-native"}')
    await inbox.stage(target, raw["receipt_id"], value)
    return raw["receipt_id"]


@pytest.mark.parametrize("environment", ["PAPER", "LIVE"])
def test_generic_provider_sources_use_same_exact_financial_identity_in_each_environment(environment):
    async def scenario():
        target = ExecutionTarget(broker="provider-v3", environment=environment,
            account_id="test-"+str(uuid4()), profile_id="fixture", expected_generation=1)
        async with database(target) as (groups, _, sessions, _):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command, adapter_id="fixture-v3")
            inbox = OptionEventInbox(sessions)
            for source, execution_id in [("provider.stream", "opaque-exec"), ("provider.history", "full:history:opaque-exec")]:
                value = fact(target, command, source)
                value["broker_execution_id"] = execution_id
                value["correlation"]["broker_order_session_key"] = "provider.order.scope"
                value["native_evidence"].update(order_namespace="provider.order.scope", match_candidate="opaque-exec")
                assert (await inbox.apply(target, await receive(inbox, target, value)))["processing_state"] == "APPLIED"
            assert len(await lots(sessions, target)) == 1
            async with sessions() as session:
                count = await row(session, "SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})
                assert count["n"] == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("rest_first,legacy", [(True, False), (False, False), (False, True)])
def test_both_arrival_orders_and_historical_ws_have_one_exact_financial_fill(rest_first, legacy):
    async def scenario():
        async with database() as (groups, fills, sessions, target):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            ws, rest = fact(target, command, "ALPACA_TRADE_UPDATES"), fact(target, command, "ALPACA_ACTIVITY_FILL")
            # Precision/timestamp variants remain original provenance without
            # rewriting the first already-published financial revision.
            rest["effective_at"] = "2026-10-05T14:00:00.001Z"
            if legacy: ws.pop("native_evidence")
            first, second = (rest, ws) if rest_first else (ws, rest)
            first_result = await inbox.apply(target, await receive(inbox, target, first))
            assert first_result["processing_state"] == "APPLIED"
            ids = [await receive(inbox, target, second) for _ in range(6)]
            results = await asyncio.gather(*(OptionEventInbox(sessions).apply(target, identity) for identity in ids))
            assert all(result["processing_state"] == "APPLIED" and result["result_ref"] == first_result["result_ref"] for result in results)
            assert [item["open_contracts"] for item in await lots(sessions, target)] == [1]
            value = await fills.get_fill(target, first_result["result_ref"]["fill_id"])
            assert value["price_decimal"] == "1.123456789012" and value["quantity_decimal"] == "1"
            async with sessions() as session:
                count = await row(session, "SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})
                alias = await row(session, "SELECT * FROM option_execution_alias WHERE account_key=:key", {"key": account_key(target)})
                assert count["n"] == 1 and alias["financial_execution_id"] == first["broker_execution_id"]
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["qty", "price", "symbol", "asset", "order", "source", "suffix-collision", "same-source-time", "different-group"])
def test_uuid_candidate_alone_cannot_override_execution_economics_or_attribution(change):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            spec2, command2 = bound_inputs(target, "second")
            await prepare(groups, sessions, spec2, command2)
            inbox = OptionEventInbox(sessions)
            original = fact(target, command, "ALPACA_ACTIVITY_FILL")
            assert (await inbox.apply(target, await receive(inbox, target, original)))["processing_state"] == "APPLIED"
            value = fact(target, command2 if change == "different-group" else command, "ALPACA_TRADE_UPDATES")
            if change == "qty": value["contracts"] = 2
            if change == "price": value["price"] = "1.2"
            if change == "symbol": value["native_evidence"]["local_symbol"] = "WRONG"
            if change == "asset": value["native_evidence"]["native_contract_id"] = IDS[7]
            if change == "order":
                value["native_evidence"]["order_id"] = value["correlation"]["broker_order_id"] = IDS[7]
            if change == "suffix-collision":
                value = fact(target, command, "ALPACA_ACTIVITY_FILL")
                value["broker_execution_id"] = "another-prefix::" + EXEC
            if change == "same-source-time":
                value = fact(target, command, "ALPACA_ACTIVITY_FILL")
                value["effective_at"] = "2026-10-05T14:00:00.001Z"
            identity = await receive(inbox, target, value)
            if change == "source":
                async with sessions() as session:
                    await session.execute("UPDATE option_order_raw_inbox SET source='unrelated-source' WHERE receipt_id=:id", {"id": identity})
            result = await inbox.apply(target, identity)
            assert result["processing_state"] == "QUARANTINED" and result["reason"] == "EXECUTION_ALIAS_CONFLICT"
            assert [item["open_contracts"] for item in await lots(sessions, target)] == [1]
    asyncio.run(scenario())


def test_alias_and_source_rows_rollback_with_financial_outbox_and_resume_after_restart(monkeypatch):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            identity = await receive(inbox, target, fact(target, command, "ALPACA_ACTIVITY_FILL"))
            async def fail(*args, **kwargs): raise RuntimeError("fixture financial failure after alias")
            monkeypatch.setattr(inbox.fills, "record_fill_in_transaction", fail)
            with pytest.raises(RuntimeError): await inbox.apply(target, identity)
            async with sessions() as session:
                assert (await row(session, "SELECT COUNT(*) AS n FROM option_execution_alias WHERE account_key=:key", {"key": account_key(target)}))["n"] == 0
            assert not await lots(sessions, target)
            assert (await OptionEventInbox(sessions).apply(target, identity))["processing_state"] == "APPLIED"
    asyncio.run(scenario())


@pytest.mark.parametrize("column", ["financial_execution_id", "financial_effective_at", "proof_hash"])
def test_alias_metadata_tampering_cannot_move_financial_identity(column):
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            await inbox.apply(target, await receive(inbox, target, fact(target, command, "ALPACA_ACTIVITY_FILL")))
            async with sessions() as session:
                await session.execute(f"UPDATE option_execution_alias SET {column}=:value WHERE account_key=:key", {"key": account_key(target), "value": "f" * (64 if column == "proof_hash" else 10)})
            result = await inbox.apply(target, await receive(inbox, target, fact(target, command, "ALPACA_TRADE_UPDATES")))
            assert result["processing_state"] == "QUARANTINED" and result["reason"] == "EXECUTION_ALIAS_CONFLICT"
            assert len(await lots(sessions, target)) == 1
    asyncio.run(scenario())


def test_same_native_uuid_on_different_contracts_stays_distinct_and_reconnect_keeps_aliases():
    async def scenario():
        async with database() as (groups, _, sessions, target):
            spec, command = bound_inputs(target)
            await prepare(groups, sessions, spec, command)
            inbox = OptionEventInbox(sessions)
            for index in range(2):
                first = fact(target, command, "ALPACA_ACTIVITY_FILL")
                if index:
                    first.update(contract_id=command.order_group.legs[1].contract_id, side=command.order_group.legs[1].side)
                    first["correlation"]["broker_order_id"] = IDS[2]
                    first["native_evidence"].update(order_id=IDS[2], native_contract_id=IDS[4], local_symbol=command.bindings[1].local_symbol)
                assert (await inbox.apply(target, await receive(inbox, target, first)))["processing_state"] == "APPLIED"
                current = target.model_copy(update={"profile_id": "new-profile", "expected_generation": 8})
                second = {**first, "broker_execution_id": EXEC,
                    "native_evidence": {**first["native_evidence"], "source": "ALPACA_TRADE_UPDATES"}}
                assert (await inbox.apply(current, await receive(inbox, current, second)))["processing_state"] == "APPLIED"
            assert len(await lots(sessions, target)) == 2
            async with sessions() as session:
                assert (await row(session, "SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)}))["n"] == 2
    asyncio.run(scenario())
