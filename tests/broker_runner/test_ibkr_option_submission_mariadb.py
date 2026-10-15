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
                for name in ("RUNNER_JOURNAL", "RUNNER_NORMALIZATION", "OPTION_DISPATCH", "LIFECYCLE_EVIDENCE"):
                    block = source.split(f"-- ATI_OPTIONS_V9_{name}_BEGIN", 1)[1].split(f"-- ATI_OPTIONS_V9_{name}_END", 1)[0]
                    block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                    for statement in block.split(";"):
                        if statement.strip(): await session.execute(statement)
            try:
                yield groups, sessions, target
            finally:
                async with sessions() as session:
                    for table in ("broker_option_fee_revision", "broker_option_flex_fee", "broker_option_flex_trade_cancel", "broker_option_flex_day", "broker_option_flex_revision",
                                  "broker_option_flex_statement", "broker_option_flex_account", "broker_option_lifecycle_evidence",
                                  "broker_option_normalization_attempt", "broker_option_normalization_cursor", "broker_option_qualification",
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

            async def calendar_reader(adapter, request):
                from src.broker_runner.options_calendar_rules import BrokerCalendarRules
                from src.broker_runner.options_certification import OptionCertificates
                from tests.broker_runner.test_options_certification import certificate
                from src.market_data.options_service import OptionMarketService
                from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
                from ati_shared_sdk.common.options.canonical import canonical_bytes
                scope = RunnerOptionContext.scope(target)
                # Reviewed broker facts below are explicit engineering inputs;
                # no real certificate or cutoff is installed in configuration.
                rule = dict(schema_version="option-broker-calendar-rule/1", broker="IBKR", environment="PAPER",
                    account_id=target.account_id, adapter_version=adapter.manifest().adapter_version,
                    underlying="SPY", on_expiry=False, date_from="2026-10-01", date_until="2026-11-06",
                    session_open="09:30", session_close="16:15", entry_cutoff="15:55", close_cutoff="16:00",
                    exercise_cutoff="17:25", source_url="https://example.test/reviewed-ib-calendar-fixture",
                    checked_at="2026-10-01T00:00:00Z", valid_from="2026-10-01T00:00:00Z",
                    valid_until="2026-11-07T00:00:00Z", rule_revision="synthetic-calendar-v1")
                rule["rule_hash"] = digest(rule)
                rules = BrokerCalendarRules.from_json(canonical_bytes([rule]).decode())
                actual = await adapter.option_capabilities(scope)
                wire = certificate(actual, broker="IBKR", ib_server_version=178, evidence_kind="BROKER_PAPER",
                    features={"calendar": [rule["rule_hash"]]}, feeds=list(actual.feeds), approval_level=None,
                    permitted_structures=[], trading_entitlement="UNKNOWN")
                runtime = RunnerOptionContext(object(), profile_service=None, active_adapter=lambda: adapter,
                    active_profile=lambda: target.profile_id, selected_profile=lambda: target.profile_id,
                    switch_guard=lambda: False, stable_identity_key_configured=True, journal=journal,
                    normalizer=normalizer, certificates=OptionCertificates([wire]), calendar_rules=rules)
                runtime._bound = None, target, "DU-OPTIONS-FIXTURE"
                async def guard(checked):
                    assert checked == scope
                    return adapter, "DU-OPTIONS-FIXTURE"
                async def verified(checked):
                    await guard(checked)
                    return adapter, adapter._option_account_binding
                runtime.guard, runtime.verified_account = guard, verified
                legs, bindings = [], []
                for index, binding in enumerate(request.bindings):
                    contract = adapter._option_catalog[binding.broker_contract_id][1]
                    leg_id = "L" + str(index + 1)
                    legs.append(dict(leg_id=leg_id, contract={"contract_id": contract.canonical_id,
                        **dataclass_to_payload(contract.key)}, ratio=1 if index == 0 else -1))
                    bindings.append(dict(leg_id=leg_id, contract_id=contract.canonical_id, broker="IBKR", environment="PAPER",
                        profile_id=target.profile_id, generation=target.expected_generation, provider_contract_id=binding.broker_contract_id,
                        local_symbol=binding.local_symbol, exchange=binding.exchange, trading_class="SPY", min_tick="0.01",
                        qualified_at=binding.qualified_at, metadata_hash=binding.metadata_version))
                query = OptionMarketCalendarQuery(context=target, legs=legs, bindings=bindings, trade_date=request.trade_date)
                async with runner_http(journal, runtime, role="market") as (client, _, _):
                    result = await OptionMarketService(client).calendar(query)
                    assert result.reason_codes == [] and result.capability_status == "IMPLEMENTED"
                    assert (result.due_at, result.entry_deadline) == ("2026-10-08T19:45:00Z", "2026-10-08T19:30:00Z")
                    assert all(row["exercise_cutoff_at"] == "2026-10-08T21:25:00Z" for row in result.calendar["sessions"])
                    assert (await OptionMarketService(client).calendar(query)).calendar["revision"] == result.calendar["revision"]
                async with sessions() as session:
                    row = (await session.execute("""SELECT raw_payload FROM broker_option_lifecycle_evidence
                        WHERE account_key=:key AND raw_hash=:hash""", {"key": account_key(target), "hash": rule["rule_hash"]})).mappings().first()
                assert row is not None and bytes(row["raw_payload"]) == canonical_bytes({k:v for k,v in rule.items() if k != "rule_hash"})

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
                async def persisted(checked, native, retained_original, raw, *, proof):
                    await native_retain(checked, native, retained_original, raw,proof=proof)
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
                    from src.broker_adapters.options.ibkr.extension import IBOptionHostExtension
                    await repository.retain_native(command, request, payload,proof=IBOptionHostExtension().preparation(payload))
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
                                       reconcile_reader=recovery, preview_reader=preview, calendar_reader=calendar_reader)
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
                await flex_cancellation_flow(journal, normalizer, collector, groups, sessions, target, opening_groups[0])
            finally:
                async with sessions() as session:
                    await session.execute("DELETE FROM broker_option_dispatch WHERE account_key=:key", {"key": account_key(target)})
    asyncio.run(scenario())


async def flex_cancellation_flow(journal, normalizer, collector, groups, sessions, target, group_id):
    """Continue the existing corrected execution through official XML import."""
    import base64
    from hashlib import sha256
    from xml.etree import ElementTree as ET
    from ati_shared_sdk.common.options.flex import FlexCoverageQuery, FlexStatementImport
    from src.broker_runner.options_lifecycle import OptionLifecycleArchive
    from tests.orders.test_options_groups_mariadb import lots
    from algo_trader_broker_adapter_ibkr_paper import IBKRPaperAdapter
    from algo_trader_broker_sdk.options import ActivityQuery, OptionVerifiedAccount

    async with sessions() as session:
        records = (await session.execute("""SELECT raw_payload FROM broker_option_raw_event
            WHERE account_key=:key AND source='IB_OPTION_CALLBACK' ORDER BY received_at,receipt_id""",
            {"key": account_key(target)})).mappings().all()
    native = next(strict_json_loads(row["raw_payload"]) for row in records
        if strict_json_loads(row["raw_payload"]).get("kind") == "execDetails"
        and strict_json_loads(row["raw_payload"])["execution"]["execId"].endswith(".02"))
    original = native["execution"]
    root = ET.Element("FlexQueryResponse", type="AF", queryName="explicit-cancel-fixture")
    statements = ET.SubElement(root, "FlexStatements", count="1")
    statement = ET.SubElement(statements, "FlexStatement", accountId=native["native_account_ref"],
        fromDate="20261007", toDate="20261007", whenGenerated="20261008;220001")
    for section in ("OptionEAE", "OpenPositions", "CashTransactions"):
        ET.SubElement(statement, section)
    trades = ET.SubElement(statement, "Trades")
    fields = dict(accountId=native["native_account_ref"], assetCategory="OPT", currency="USD", levelOfDetail="EXECUTION",
        conid=str(native["contract"]["conId"]), symbol=native["contract"]["localSymbol"], multiplier="100",
        buySell="BUY", quantity="2", tradePrice="1.24", tradeDate="20261007", tradeID="native-trade-1",
        transactionID="native-transaction-1", ibExecID=original["execId"], ibCommissionCurrency="USD",
        ibCommission="-0.62", taxes="0", proceeds="-248", netCash="-248.62")
    ET.SubElement(trades, "Trade", **fields)
    ET.SubElement(trades, "Trade", **{**fields, "tradeID": "native-cancel-2", "transactionID": "native-transaction-2",
        "quantity": "-2", "origTradeID": "native-trade-1", "origTransactionID": "native-transaction-1",
        "origTradeDate": "20261007", "origTradePrice": "1.24", "ibCommission": "0.62",
        "proceeds": "248", "netCash": "248.62"})
    raw = ET.tostring(root)
    archive = OptionLifecycleArchive(sessions)
    scope = RunnerOptionContext.scope(target)
    ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: [native["native_account_ref"]])
    async def read_options(operation): return await operation(ib)
    # The previous native walkthrough disposes its client. This new process
    # consumes persisted execution proofs with an explicit synthetic connection.
    adapter = IBKRPaperAdapter({}, client=SimpleNamespace(read_options=read_options,
        connection_state_snapshot=lambda: dict(connected=True, connected_since="fixture-import-connection")))
    adapter.bind_option_account(OptionVerifiedAccount(scope, "IBKR", native["native_account_ref"]))
    async def guard(checked):
        assert checked == scope
        return adapter, native["native_account_ref"]
    async def verified(checked):
        await guard(checked)
        return adapter, adapter._option_account_binding
    runtime = SimpleNamespace(guard=guard, verified_account=verified, normalizer=normalizer)
    before = (await journal.page(query(target))).head_sequence
    request = FlexStatementImport(context=target, file_hash=sha256(raw).hexdigest(), xml_base64=base64.b64encode(raw).decode())
    async with runner_http(journal, runtime, role="account") as (client, _, app):
        app.state.option_lifecycle_archive = archive
        coverage_query = FlexCoverageQuery(context=target, from_date="2026-10-07", to_date="2026-10-07")
        empty_coverage = await client.option_flex_coverage(coverage_query)
        assert not empty_coverage.complete and empty_coverage.missing_dates == ["2026-10-07"] and not empty_coverage.days
        async def coverage_file():
            async with sessions() as session:
                saved = (await session.execute("""SELECT file_hash FROM broker_option_flex_day
                    WHERE account_key=:key AND trade_date='2026-10-07'""", {"key": account_key(target)})).mappings().first()
            return saved["file_hash"] if saved else None

        async def resume_coverage(file_hash):
            # A new archive instance and the ordinary no-token read recover
            # coverage after publication; no re-upload or new broker fetch.
            app.state.option_lifecycle_archive = OptionLifecycleArchive(sessions)
            page = await client.option_lifecycle_events(ActivityQuery(**dataclass_to_payload(scope), since=None, cursor=None, limit=100))
            assert page.complete and await coverage_file() == file_hash
            coverage = await client.option_flex_coverage(coverage_query)
            assert coverage.complete and not coverage.missing_dates and not coverage.unresolved_refs
            assert [(day.report_date, day.file_hash) for day in coverage.days] == [("2026-10-07", file_hash)]
            assert (await client.option_flex_coverage(coverage_query)).coverage_hash == coverage.coverage_hash
            wider = await client.option_flex_coverage(coverage_query.model_copy(update={"from_date":"2026-10-06", "to_date":"2026-10-08"}))
            assert not wider.complete and wider.missing_dates == ["2026-10-06", "2026-10-08"]
            assert wider.days == coverage.days
        # The original commission is provisional until the closed-day statement
        # matches the retained native execution. A newer statement may correct
        # only the fee; it must not add a financial execution or owned lot.
        fee_tree = deepcopy(root)
        fee_statement = fee_tree.find("FlexStatements/FlexStatement")
        fee_statement.set("whenGenerated", "20261008;210001")
        fee_trades = fee_statement.find("Trades")
        fee_trades.remove(fee_trades[1])
        fee_trades[0].attrib.update(ibCommissionCurrency="USD", ibCommission="-0.6", taxes="0",
            proceeds="-248", netCash="-248.6")
        async def import_fee(tree):
            data = ET.tostring(tree)
            body = FlexStatementImport(context=target, file_hash=sha256(data).hexdigest(), xml_base64=base64.b64encode(data).decode())
            pending = await client.import_option_flex_statement(body)
            assert not pending.complete and any(item.startswith("FLEX_FEE_PENDING:") for item in pending.unresolved_refs)
            assert await coverage_file() != body.file_hash
            retained_coverage = await client.option_flex_coverage(coverage_query)
            assert not retained_coverage.complete and any(item.startswith("FLEX_FEE_PENDING:") for item in retained_coverage.unresolved_refs)
            assert retained_coverage.days == empty_coverage.days or retained_coverage.days[0].file_hash != body.file_hash
            await RunnerOptionNormalizer(journal).replay(adapter, target)
            await resume_coverage(body.file_hash)
            settled = await client.import_option_flex_statement(body)
            assert settled.complete and await client.import_option_flex_statement(body) == settled
            await collector.ingest(await journal.page(query(target)))
            await collector.replay(target)
        await import_fee(fee_tree)
        fee_statement.set("whenGenerated", "20261008;210002")
        fee_trades[0].attrib.update(ibCommission="-0.62", netCash="-248.62")
        await import_fee(fee_tree)
        async with sessions() as session:
            rows = (await session.execute("SELECT revision,status,fee_cash FROM option_fee_revision WHERE account_key=:key ORDER BY revision",
                {"key": account_key(target)})).mappings().all()
            assert [(r["revision"], r["status"], str(r["fee_cash"])) for r in rows][-2:] == [(3, "FINAL", "0.600000000000"), (4, "FINAL", "0.620000000000")]
            count = (await session.execute("SELECT COUNT(*) AS n FROM option_execution_identity WHERE account_key=:key", {"key": account_key(target)})).mappings().one()
            assert count["n"] == 2
        assert sum(abs(item["signed_remaining_contracts"]) for item in await lots(sessions, target)) == 2
        before = (await journal.page(query(target))).head_sequence
        receipt = await client.import_option_flex_statement(request)
        assert not receipt.complete and any(item.startswith("FLEX_TRADE_CANCEL_PENDING:") for item in receipt.unresolved_refs)
        assert any(item.startswith("FLEX_FEE_PENDING:") for item in receipt.unresolved_refs)
        assert await coverage_file() != request.file_hash
        await RunnerOptionNormalizer(journal).replay(adapter, target)
        await resume_coverage(request.file_hash)
        receipt = await client.import_option_flex_statement(request)
        assert receipt.complete
        # Both independent receipts retain their raw source and normalized fact.
        assert (await journal.page(query(target))).head_sequence == before + 4
        await RunnerOptionNormalizer(journal).replay(adapter, target)
        assert await client.import_option_flex_statement(request) == receipt
    page = await journal.page(query(target, after=before))
    bust = next(event.fact for event in page.events if event.kind == "NORMALIZED"
        and event.fact.kind == "EXECUTION" and event.fact.is_bust)
    assert bust.kind == "EXECUTION" and bust.is_bust and bust.revision == 3
    assert bust.contracts is None and bust.price is None
    await collector.ingest(page)
    await collector.replay(target)
    assert all(item["signed_remaining_contracts"] == 0 for item in await lots(sessions, target))
    state = await groups.details(target, group_id)
    assert "ALLOCATION_PENDING" in state["progress_reasons"]
    async with sessions() as session:
        fees = (await session.execute("SELECT revision,status,fee_cash FROM option_fee_revision WHERE account_key=:key ORDER BY revision",
            {"key": account_key(target)})).mappings().all()
        assert [(row["revision"], row["status"]) for row in fees] == [(1, "PROVISIONAL"), (2, "PROVISIONAL"), (3, "FINAL"), (4, "FINAL"), (5, "FINAL")]
        assert str(fees[-1]["fee_cash"]) == "0E-12"
    later = deepcopy(native)
    later["execution"]["execId"] = original["execId"].rpartition(".")[0] + ".03"
    from ati_shared_sdk.common.options.canonical import canonical_bytes
    received = await journal.receive(target, source="IB_OPTION_CALLBACK", raw_payload=canonical_bytes(later),
        native_event_id=later["execution"]["execId"])
    assert not await RunnerOptionNormalizer(journal).process(adapter, target, received.raw.receipt_id)
    async with sessions() as session:
        result = (await session.execute("SELECT reason FROM broker_option_normalization_attempt WHERE receipt_id=:id",
            {"id": received.raw.receipt_id})).mappings().first()
        assert result["reason"] == "FLEX_TRADE_CANCEL_REVIEW"
    assert all(item["signed_remaining_contracts"] == 0 for item in await lots(sessions, target))
