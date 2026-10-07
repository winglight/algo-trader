"""Reuse the native IB walkthrough with durable Runner preparation storage."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import importlib.util
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads, utc_datetime, utc_string
from ati_shared_sdk.common.options.cancel import OptionCancelCommand, OptionCancelRequest, OptionCancelApproval
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.contract import content_hash
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import QualificationBatch, QualificationRequest, QualificationResult, OptionCancelAcknowledgement, option_from_payload
from ati_shared_sdk.common.options.order_events import client_order_reference
from src.broker_runner.option_dispatch import OptionDispatchRepository, GuardedOptionDispatch
from src.broker_runner.option_cancel import GuardedOptionCancel
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_journal import RunnerOptionJournal
from src.broker_runner.options_normalization import RunnerOptionNormalizer
from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.orders.options_collector import OptionJournalCollector
from tests.orders.test_options_groups_mariadb import database, FIXTURE, rehash, prepare
from tests.broker_runner.test_options_context_mariadb import database as context_database, proof
from tests.broker_runner.test_options_journal_mariadb import query, runner_http

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


@asynccontextmanager
async def ib_database():
    async with context_database() as (contexts, native_hash, _):
        target = await contexts.activate(proof(native_hash, broker="IBKR", profile_id="fixture-profile"))
        async with database(target) as (groups, _, sessions, _):
            source = (ROOT / "data/algo_trader.sql").read_text()
            async with sessions() as session:
                for name in ("RUNNER_JOURNAL", "RUNNER_NORMALIZATION", "OPTION_DISPATCH"):
                    block = source.split(f"-- ATI_OPTIONS_V9_{name}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{name}_END", 1)[0]
                    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                    for statement in block.split(";"):
                        if statement.strip(): await session.execute(statement)
            try:
                yield groups, sessions, target
            finally:
                async with sessions() as session:
                    for table in ("broker_option_normalization_attempt", "broker_option_normalization_cursor", "broker_option_qualification",
                                  "broker_option_event_outbox", "broker_option_watermark", "broker_option_raw_event", "broker_option_journal_account", "broker_option_cancel", "broker_option_dispatch"):
                        await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": account_key(target)})


def test_ib_opt_and_bag_retain_native_identity_before_socket_send(monkeypatch):
    async def scenario():
        async with ib_database() as (groups, sessions, target):
            repository = OptionDispatchRepository(sessions)
            journal = RunnerOptionJournal(sessions)
            normalizer = RunnerOptionNormalizer(journal)
            retained, opening_groups = [], []
            commands = {}

            async def preview(adapter, request):
                scope = RunnerOptionContext.scope(target)
                async def guard(checked):
                    assert checked == scope
                    return adapter, "DU-OPTIONS-FIXTURE"
                async def verified(checked):
                    await guard(checked)
                    return adapter, adapter._option_account_binding
                runtime = SimpleNamespace(guard=guard, verified_account=verified)
                async with runner_http(journal, runtime, role="risk") as (client, _, _):
                    return await client.preview_option_order(request)

            async def recovery(adapter, _request):
                scope = RunnerOptionContext.scope(target)
                async def current_target(): return target
                async def guard(checked):
                    assert checked == scope
                    return adapter, "DU-OPTIONS-FIXTURE"
                async def verified(checked):
                    await guard(checked)
                    return adapter, adapter._option_account_binding
                # The walkthrough already binds an explicit fixture account;
                # acquisition/replay and retained order lookup are real.
                runtime = SimpleNamespace(current_target=current_target, scope=RunnerOptionContext.scope,
                    guard=guard, verified_account=verified, normalizer=normalizer)
                progress = await RunnerOptionActivityWorker(runtime, None, None, repository).run_once()
                return progress["reconciliation"]

            async def cancel_sender(adapter, original, request, retain):
                command = OptionCancelCommand(request=OptionCancelRequest(context=target,
                    command_id=request.command_id, expected_version=1, reason="fixture-native-cancel"),
                    original=commands[original.command_id], parent_order_ref=request.parent_order_ref,
                    guardian_instance_id="fixture-guardian", guardian_epoch=1)
                # Current verified identity and Orders policy are explicit
                # fixtures; actual Runner cancellation/gate/storage is exercised.
                context = RunnerOptionContext(object(), profile_service=None, active_adapter=lambda: adapter,
                    active_profile=lambda: target.profile_id, selected_profile=lambda: target.profile_id,
                    switch_guard=lambda: False, stable_identity_key_configured=True)
                async def verified(scope):
                    assert scope == RunnerOptionContext.scope(target)
                    return adapter, adapter._option_account_binding
                context.verified_account = verified
                async def authorize(checked):
                    assert checked == command
                    now = datetime.now(timezone.utc)
                    return OptionCancelApproval(command_hash=command.command_hash, checked_at=utc_string(now),
                                                valid_until=utc_string(now + timedelta(seconds=2)))
                service = GuardedOptionCancel(GuardedOptionDispatch(repository, context,
                    orders=SimpleNamespace(authorize_cancel=authorize)))
                native_retain = service.retain_native
                async def persisted(checked, native, retained_original, raw):
                    await native_retain(checked, native, retained_original, raw)
                    async with sessions() as session:
                        row = (await session.execute("""SELECT * FROM broker_option_cancel
                            WHERE account_key=:key AND command_id=:id""",
                            dict(key=account_key(target), id=request.command_id))).mappings().first()
                    assert row["phase"] == "SENDING" and row["prepared_native_hash"] == digest(strict_json_loads(raw))
                    assert strict_json_loads(row["prepared_native_payload"]) == strict_json_loads(raw)
                    await retain(raw)
                service.retain_native = persisted
                receipt = await service.submit(command)
                assert await service.recover(command) == receipt
                assert await service.submit(command) == receipt
                return option_from_payload(OptionCancelAcknowledgement, receipt.native)

            async def consume_event(adapter, event):
                values = tuple(QualificationResult(binding.canonical_id, "EXACT", binding, contract, ())
                    for binding, contract, _ in adapter._option_catalog.values())
                await normalizer.save_qualifications(target,
                    QualificationRequest(**dataclass_to_payload(event.scope), contracts=tuple(v.contract for v in values)),
                    QualificationBatch(values, values[0].binding.qualified_at), adapter.adapter_id)
                receipt = await journal.receive(target, source=event.source, raw_payload=event.raw_payload,
                                                native_event_id=event.native_event_id)
                assert await normalizer.process(adapter, target, receipt.raw.receipt_id)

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
                if opening:
                    spec = deepcopy(FIXTURE["spec"])
                    binding = wire["bindings"][0]
                    economic = {**spec["legs"][0]["contract"], "contract_id": binding["contract_id"],
                                "strike": "590", "expiry": "2026-10-16"}
                    binding["metadata_hash"] = digest(economic)
                    spec.update(execution_target=target.model_dump(mode="json"), basket_id=target.account_id,
                        legs=[dict(leg_id="L1", contract=economic, ratio=1)], bindings=wire["bindings"])
                    spec["order_policy"]["entry_signed_limit"] = request.signed_limit
                    spec = OptionExecutionSpec.model_validate(spec)
                    plan_hash = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
                    group.update(basket_id=spec.basket_id, plan_hash=plan_hash,
                        round_id=target.account_id + "-round", protection_session_id=target.account_id + "-session", guardian_epoch=1)
                    request = replace(request, plan_hash=plan_hash)
                command = rehash(wire)
                commands[request.command_id] = command
                if opening:
                    await prepare(groups, sessions, spec, command)
                    opening_groups.append(group["order_group_id"])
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
                await module.read_flow(monkeypatch, scope=RunnerOptionContext.scope(target), exercise_orders=True,
                                       gate_factory=factory, consume_event=consume_event, cancel_sender=cancel_sender,
                                       reconcile_reader=recovery, preview_reader=preview)
                assert len(retained) == 2 and len({(r["client_id"], r["order_id"]) for r in retained}) == 2
                collector = OptionJournalCollector(sessions, None, None)
                await collector.ingest(await journal.page(query(target)))
                await collector.replay(target)
                assert (await groups.details(target, opening_groups[0]))["order_group"]["status"] == "FILLED"
                async with sessions() as session:
                    rows = (await session.execute("""SELECT f.quantity_decimal,f.price_decimal,f.commission_decimal
                        FROM order_fills f JOIN orders o ON o.id=f.order_id WHERE o.execution_target_id=:key""",
                        {"key": account_key(target)})).mappings().all()
                    assert len(rows) == 1
                    assert tuple(str(rows[0][name]) for name in ("quantity_decimal", "price_decimal", "commission_decimal")) == (
                        "2.000000000000", "1.240000000000", "0.600000000000")
                    revisions = (await session.execute("""SELECT revision,broker_execution_id FROM option_execution_identity
                        WHERE account_key=:key ORDER BY revision""", {"key": account_key(target)})).mappings().all()
                    assert [row["revision"] for row in revisions] == [1, 2]
                    assert len({row["broker_execution_id"] for row in revisions}) == 1
                    fees = (await session.execute("""SELECT revision,status FROM option_fee_revision
                        WHERE account_key=:key ORDER BY revision""", {"key": account_key(target)})).mappings().all()
                    assert [(row["revision"], row["status"]) for row in fees] == [(1, "PROVISIONAL"), (2, "PROVISIONAL")]
            finally:
                async with sessions() as session:
                    await session.execute("DELETE FROM broker_option_dispatch WHERE account_key=:key", {"key": account_key(target)})
    asyncio.run(scenario())
