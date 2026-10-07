"""Reuse the native IB walkthrough with durable Runner preparation storage."""

import asyncio
from copy import deepcopy
from dataclasses import replace
import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import client_order_reference
from src.broker_runner.option_dispatch import OptionDispatchRepository
from src.broker_runner.options_context import RunnerOptionContext
from tests.orders.test_options_groups_mariadb import database, FIXTURE, rehash

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


def test_ib_opt_and_bag_retain_native_identity_before_socket_send(monkeypatch):
    async def scenario():
        target = ExecutionTarget(account_id="ib-send-" + str(uuid4()), broker="IBKR", environment="PAPER",
                                 profile_id="fixture-profile", expected_generation=1)
        async with database(target) as (_, _, sessions, _):
            block = (ROOT / "data/algo_trader.sql").read_text().split("-- ATI_OPTIONS_V9_OPTION_DISPATCH_BEGIN", 1)[1].split("-- ATI_OPTIONS_V9_OPTION_DISPATCH_END", 1)[0]
            async with sessions() as session:
                for statement in block.split(";"):
                    if statement.strip():
                        await session.execute(statement)
            repository = OptionDispatchRepository(sessions)
            retained = []

            async def factory(request, shape):
                wire = deepcopy(FIXTURE["commands"][0])
                group = wire["order_group"]
                opening = request.legs[0].position_effect == "OPEN"
                group.update(execution_target=target.model_dump(mode="json"), order_group_id=target.account_id + request.command_id,
                    command_id=request.command_id, action="OPEN" if opening else "CLOSE", plan_hash=request.plan_hash,
                    groups=request.groups, signed_limit=request.signed_limit,
                    reservation_id=request.authorization_ref if opening else None,
                    close_permit_id=None if opening else request.authorization_ref,
                    legs=[dict(leg_id=leg.leg_id, contract_id=leg.binding.canonical_id, ratio_qty=leg.ratio,
                               side=leg.side, position_intent=leg.side + "_TO_" + leg.position_effect) for leg in request.legs])
                wire.update(quote_snapshot_hash=request.quote_snapshot_ref, expires_at=request.valid_until,
                    bindings=[dict(leg_id=leg.leg_id, contract_id=leg.binding.canonical_id, broker="IBKR", environment="PAPER",
                        profile_id=target.profile_id, generation=1, provider_contract_id=leg.binding.broker_contract_id,
                        local_symbol=leg.binding.local_symbol, exchange="SMART", trading_class="SPY", min_tick="0.01",
                        qualified_at=leg.binding.qualified_at, metadata_hash=leg.binding.metadata_version) for leg in request.legs],
                    closing_lot_allocations=[] if opening else [dict(lot_id="fixture-" + leg.leg_id,
                        leg_id=leg.leg_id, contracts=request.groups * leg.ratio) for leg in request.legs])
                command = rehash(wire)
                request = replace(request, client_order_id=client_order_reference(target, group["order_group_id"]))

                class FixtureApproval:
                    # This test exercises native persistence/transport. The
                    # Orders/Risk policy authorization remains an explicit fixture.
                    def check(self, checked, now):
                        assert checked == command and now < utc_datetime(command.expires_at)
                    def model_dump(self, **kwargs):
                        return {"fixture": "ib-native-preparation-authority"}

                await repository.begin(command, FixtureApproval(), request)
                async def retain(payload):
                    await repository.retain_native(command, request, payload)
                    async with sessions() as session:
                        row = (await session.execute("""SELECT prepared_native_payload,prepared_native_hash,phase
                            FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id""",
                            {"key": account_key(target), "id": group["order_group_id"]})).mappings().first()
                    prepared = strict_json_loads(payload)
                    assert strict_json_loads(row["prepared_native_payload"]) == prepared
                    assert row["prepared_native_hash"] == digest(prepared) and row["phase"] == "SENDING"
                    # A fresh repository can recover the same semantic command;
                    # SENDING still cannot become another native attempt.
                    assert await OptionDispatchRepository(sessions).native_request(request, request.client_order_id) == request
                    with pytest.raises(OptionDomainError, match="OPTION_DISPATCH_UNKNOWN"):
                        await OptionDispatchRepository(sessions).receipt(command)
                    retained.append(prepared)
                return request, retain

            try:
                path = ROOT / "adapters/packages/ibkr-paper/tests/test_options_reads.py"
                spec = importlib.util.spec_from_file_location("ib_native_submission_walkthrough", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                await module.read_flow(monkeypatch, scope=RunnerOptionContext.scope(target), exercise_orders=True, gate_factory=factory)
                assert len(retained) == 2 and len({(r["client_id"], r["order_id"]) for r in retained}) == 2
            finally:
                async with sessions() as session:
                    await session.execute("DELETE FROM broker_option_dispatch WHERE account_key=:key", {"key": account_key(target)})
    asyncio.run(scenario())
