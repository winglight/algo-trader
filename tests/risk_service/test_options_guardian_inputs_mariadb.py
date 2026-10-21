"""Guardian consumes real Orders/Account APIs and storage with synthetic broker facts."""

import asyncio
import csv
import io
import json
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionContractQuery, OptionHistoryRequest, QualificationRequest, QuoteSubscription, ReconcileOptionsRequest

from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.broker.options_events import native_event_facts
from ati_shared_sdk.common.options.broker_journal import JournalPage
from ati_shared_sdk.common.options.canonical import utc_string, utc_datetime
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.entry_client import OptionEntryClient
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.entry_authorization import option_reservation_id
from ati_shared_sdk.common.options.market import OptionMarketEvidence
from ati_shared_sdk.common.options.model_pricing import ModelResearchInputs
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarEvidence, calendar_deadlines
from algo_trader_broker_sdk.options_calendar import OptionCalendar
from algo_trader_broker_sdk.options import option_from_payload
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.market_calendar import OptionMarketCalendarQuery
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.protection import OptionProtectionClient
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchAuthorityClient
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from src.account.options_projection import RunnerAccountEvidence
from src.account.options_repository import OptionAccountRepository
from src.account.options_service import OptionAccountEvidenceService
from src.options_service.application import create_app as local_options_app
from src.options_service.repository import LocalOptionsRepository
from src.options_service.service import LocalOptionsService
from src.options_service.imports import LocalImportService
from ati_shared_sdk.common.options.exchange import ExchangeAudience, SelectionExchangeVerifier, TrustedExchangeKey, sign_selection_bundle
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.models import OptionSelection, SelectionBundlePayload
from ati_shared_sdk.common.options.emergency import OptionEmergencyState
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from src.orders.options_collector import OptionJournalCollector
from src.orders.options_leases import OptionWriterLeaseRepository
from src.orders.options_group_service import OptionGroupService
from ati_shared_sdk.common.options.cancel import OptionCancelClient, OptionCancelRequest
from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
from src.orders.options_lifecycle_allocation import OptionLifecycleAllocationService
from src.orders.routes.options_lifecycle import router as lifecycle_router
from src.orders.options_terminal import OptionTerminalService
from src.orders.options_emergency import OptionEmergencyService
from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest
from ati_shared_sdk.common.options.allocation_reconciliation import ALLOCATION_CHANGED, ProtectionAllocationReceipt
from ati_shared_sdk.common.options.orders_control import WriterLeaseClaim
from src.orders.options_inbox import OptionEventInbox
from src.orders.options_lease_service import OptionWriterLeaseService
from src.orders.options_ownership_evidence import OptionOwnershipRepository, OptionOwnershipService
from src.orders.routes.options_leases import router as leases_router
from src.orders.routes.options_protection import router as inputs_router
from src.orders.routes.options_ownership import router as ownership_router
from src.orders.routes.options_events import router as events_router
from src.orders.routes.options_groups import router as groups_router
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import OptionProtectionRepository
from src.risk_service.routes.options_protection import router as risk_router
from src.risk_service.routes.options_close_permits import router as permits_router
from src.risk_service.routes.options_entry import router as entry_router, preparation_router
from src.risk_service.routes.exposure import activation_router
from src.risk_service.routes.system import router as risk_health_router
from src.orders.routes.system import router as orders_health_router
from src.risk_service.options_entry_service import OptionEntryPolicies, OptionEntryService
from src.risk_service.exposure_account_collector import ExposureAccountCollector
from src.risk_service.exposure_service import ExposureService
from tests.account.test_options_api_security import app_for as account_app
from tests.account.test_options_repository_mariadb import evidence, copy
from tests.orders.test_options_groups_mariadb import database as orders_database, inputs, rehash, record, execution
from tests.risk_service.test_exposure_repository_mariadb import database
from tests.market_data.options_quotes_fixture import market_environment
from tests.options_http_fixture import options_http_client

ROOT = Path(__file__).resolve().parents[2]
upgrade_module = importlib.util.spec_from_file_location("options_upgrade_guard",
    os.getenv('ATI_OPTIONS_TEST_UPGRADE_GUARD') or ROOT.parent / "algo-trader-ib/scripts/options_upgrade_guard.py")
upgrade_guard = importlib.util.module_from_spec(upgrade_module)
upgrade_module.loader.exec_module(upgrade_guard)
pytestmark = pytest.mark.integration


def test_guardian_tracks_owned_open_and_close_quantities_through_independent_account_http():
    stage_flow = os.getenv('ATI_OPTIONS_T08_STAGE_FLOW_TEST') == 'true'
    model_flow = os.getenv('ATI_OPTIONS_MODEL_ENTRY_FLOW_TEST') == 'true'
    model_flow_kind = os.getenv('ATI_OPTIONS_MODEL_ENTRY_FLOW_KIND', 'T05')
    assert model_flow_kind in {'T03', 'T05'}
    async def scenario():
        async with database() as (exposure, scope, _, sessions):
            target = ExecutionTarget(**scope.model_dump(), profile_id="profile", expected_generation=7)
            async with orders_database(target) as (groups, fills, order_sessions, _):
                sql = (ROOT / "data/algo_trader.sql").read_text()
                async with sessions() as session:
                    for suffix in ("PROTECTION", "ACCOUNT", "OPTION_DISPATCH", "LIFECYCLE_EVIDENCE", "ENTRY_POLICY", "LOCAL_ORCHESTRATION", "LOCAL_IMPORTS"):
                        block = sql.split(f"-- ATI_OPTIONS_V9_{suffix}_BEGIN")[1].split(f"-- ATI_OPTIONS_V9_{suffix}_END")[0]
                        block = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("--"))
                        for statement in block.split(";"):
                            if statement.strip(): await session.execute(statement)
                spec, command = inputs(target)
                # Inbox and background jobs are user scoped. A fixed fixture
                # user can see unfinished imports from an earlier interrupted run.
                spec = copy(spec, confirmation=copy(spec.confirmation,
                    confirmed_by="guardian-test-" + scope.account_id).model_dump(mode="json"))
                now = datetime.now(timezone.utc)
                # Keep this same synthetic two-leg flow usable after the
                # original fixture expiry; production expiry checks stay intact.
                today = now.astimezone(ZoneInfo("America/New_York")).date()
                if spec.legs[0].contract.expiry < today.isoformat():
                    expiry = (today + timedelta(days=(4 - today.weekday()) % 7 or 7)).isoformat()
                    contracts = {}
                    legs, bindings = [], []
                    for leg in spec.legs:
                        contract = leg.contract.model_dump(mode="json")
                        contract["expiry"] = expiry
                        contract["contract_id"] = "opt_" + content_hash("CanonicalContract", contract)
                        contracts[leg.contract.contract_id] = contract["contract_id"]
                        legs.append({**leg.model_dump(mode="json"), "contract": contract})
                    for binding in spec.bindings:
                        local_symbol = binding.local_symbol.replace(spec.legs[0].contract.expiry.replace("-", "")[2:], expiry.replace("-", "")[2:], 1)
                        contract = next(leg["contract"] for leg in legs if leg["leg_id"] == binding.leg_id)
                        bindings.append({**binding.model_dump(mode="json"), "contract_id": contracts[binding.contract_id],
                            "local_symbol": local_symbol, "metadata_hash": digest(contract)})
                    spec = copy(spec, legs=legs, bindings=bindings)
                    command_wire = command.model_dump(mode="json")
                    for leg in command_wire["order_group"]["legs"]:
                        leg["contract_id"] = contracts[leg["contract_id"]]
                    command_wire["bindings"] = bindings
                    command_wire["order_group"]["plan_hash"] = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
                    command = rehash(command_wire)
                exposure.clock = lambda: datetime.now(timezone.utc)
                spec = copy(spec, entry_policy=copy(spec.entry_policy,
                    trade_date=(now - timedelta(minutes=1)).astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                    valid_from=utc_string(now - timedelta(minutes=1)), entry_deadline=utc_string(now + timedelta(minutes=20)),
                    daily_round_limit=2, mode="DAILY_FIRST_APPROVED").model_dump(mode="json"),
                    order_policy=copy(spec.order_policy, entry_signed_limit="1.5", max_adverse_slippage="0.1", max_attempts=2).model_dump(mode="json"),
                    risk_policy=copy(spec.risk_policy, max_loss_cash="350", max_bp_claim="350").model_dump(mode="json"),
                    exit_policy=copy(spec.exit_policy, due_at=utc_string(now + timedelta(hours=1))).model_dump(mode="json"))
                spec = copy(spec, bindings=[copy(item, provider_contract_id=str(uuid4())).model_dump(mode="json") for item in spec.bindings],
                    exit_policy=copy(spec.exit_policy, due_at=utc_string(datetime.now(timezone.utc) + timedelta(hours=1))).model_dump(mode="json"))
                if stage_flow:
                    spec = copy(spec, exit_policy=copy(spec.exit_policy, rule=None, trailing_enabled=False,
                        trailing_distance=None,trailing_activation_profit=None,
                        profit_gate=dict(activation_profit_cash_per_group='20',retained_profit_cash_per_group='0',
                            closing_fee_bound_cash_per_group='10',exit_slippage_bound_cash_per_group='10',
                            stage_close_groups=1,stage_profit_cash_per_group='80')).model_dump(mode='json'))
                command_wire = command.model_dump(mode="json")
                command_wire["bindings"] = spec.model_dump(mode="json")["bindings"]
                command_wire["order_group"]["plan_hash"] = content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
                command = rehash(command_wire)
                tokens = {"risk": "r" * 32, "account": "a" * 32, "options": "p" * 32, "orders": "o" * 32, "broker-runner": "b" * 32}
                guard = SimpleNamespace(guard=AsyncMock(), current=AsyncMock(return_value=target))
                async def journal(query):
                    return JournalPage(context=query.context, after_sequence=query.after_sequence, head_sequence=query.after_sequence,
                        next_sequence=query.after_sequence, has_more=False, events=[])
                runner = SimpleNamespace(option_journal_events=journal)
                orders_app = FastAPI()
                orders_app.include_router(orders_health_router)
                orders_app.add_exception_handler(OptionDomainError, option_error_response)
                orders_app.state.options_service_auth = OptionServiceAuth(tokens)
                orders_app.state.option_writer_service = OptionWriterLeaseService(OptionWriterLeaseRepository(order_sessions), guard)
                orders_app.state.option_ownership_service = OptionOwnershipService(OptionOwnershipRepository(order_sessions), guard, runner)
                orders_app.state.option_journal_collector = OptionJournalCollector(order_sessions, runner, guard)
                for router in (leases_router, inputs_router, ownership_router, events_router, groups_router, lifecycle_router):
                    orders_app.include_router(router)
                repository = OptionProtectionRepository(exposure)
                risk_app = FastAPI()
                risk_app.include_router(risk_health_router)
                risk_app.state.options_service_auth = OptionServiceAuth(tokens)
                risk_app.add_exception_handler(OptionDomainError, option_error_response)
                risk_app.state.option_protection_repository = repository
                risk_app.include_router(risk_router)
                risk_app.include_router(permits_router)
                risk_app.include_router(entry_router)
                risk_app.include_router(preparation_router)
                risk_app.include_router(activation_router)
                actual = {leg.leg_id: 0 for leg in spec.legs}
                class Broker:
                    async def guard_target(self, checked):
                        assert checked == target
                    async def option_account_capabilities(self, checked):
                        return copy(evidence(checked, datetime.now(timezone.utc))[2], permitted_structures=["LONG_CALL", "CALL_DEBIT_VERTICAL"])
                    async def option_account_observation(self, checked):
                        reader = RunnerAccountEvidence(market.account_runner)
                        observation = await reader.option_account_observation(checked)
                        assert observation.equity_cash == "10000.123456789012"
                        assert observation.option_buying_power == "8000" and observation.positions_complete and observation.orders_complete
                        assert not observation.executions_complete and not observation.lifecycle_complete
                        assert not observation.unresolved_positions
                        # Existing synthetic journal facts supply completeness
                        # for this flow only; native readers never certify it.
                        return copy(observation, executions_complete=True, lifecycle_complete=True, quality_reasons=[])
                cloud_peer = None
                try:
                    async with options_http_client(orders_app, "http://orders") as orders_http, options_http_client(risk_app, "http://risk") as risk_http:
                        orders = OptionOrdersClient("http://orders", service_token=tokens["risk"], client=orders_http)
                        orders_app.state.option_group_service = OptionGroupService(groups, guard=guard,
                            risk=OptionProtectionClient("http://risk", service_token=tokens["orders"], client=risk_http))
                        account_orders = OptionOrdersClient("http://orders", service_token=tokens["account"], client=orders_http)
                        account_source = OptionAccountEvidenceService(OptionAccountRepository(sessions), broker=Broker(), orders=account_orders)
                        authority = OptionDispatchAuthorityClient("http://orders", service_token=tokens["broker-runner"], client=orders_http)
                        async with options_http_client(account_app(account_source, tokens), "http://account") as account_http, market_environment(spec, tokens, dispatch_sessions=sessions, dispatch_authority=authority) as market:
                            market.native.actual = actual
                            native_scope = RunnerAccountEvidence.scope(target)
                            capabilities = await market.client.capabilities(target)
                            assert capabilities.scope == native_scope and capabilities.quotes.status == "PAPER_CERTIFIED"
                            catalog = await market.client.contracts(target, OptionContractQuery(**dataclass_to_payload(native_scope),
                                underlying="SPY", expiry_from=spec.legs[0].contract.expiry, expiry_to=spec.legs[0].contract.expiry,
                                right="C", strike_min=None, strike_max=None, cursor=None, limit=100))
                            assert catalog.complete and {item.canonical_id for item in catalog.contracts} == {leg.contract.contract_id for leg in spec.legs}
                            qualified = await market.client.resolve(target, QualificationRequest(**dataclass_to_payload(native_scope), contracts=catalog.contracts))
                            calendar = await market.client.calendar(OptionMarketCalendarQuery(context=target, legs=list(spec.legs),
                                bindings=list(spec.bindings), trade_date=spec.legs[0].contract.expiry))
                            assert not calendar.reason_codes
                            assert calendar.due_at == spec.legs[0].contract.expiry + "T19:15:00Z"
                            assert calendar.entry_deadline == spec.legs[0].contract.expiry + "T19:00:00Z"
                            assert all(row["broker_entry_cutoff_at"].endswith("T19:30:00Z") for row in calendar.calendar["sessions"])
                            quotes = await market.client.stream_quotes(target, QuoteSubscription(**dataclass_to_payload(native_scope),
                                bindings=tuple(item.binding for item in qualified.results), feed="OPRA", purpose="PROTECTION",
                                max_age_ms=1000, max_leg_skew_ms=1000, owner_id="fixture-market", lease_seconds=15), pubsub=market.bus)
                            try:
                                received = {}
                                while len(received) < len(spec.legs):
                                    quote = await asyncio.wait_for(anext(quotes), 5)
                                    assert quote.quality == "EXECUTABLE" and quote.entitlement_scope == target.account_id
                                    received[quote.canonical_id] = quote
                                assert {quote.bid for quote in received.values()} == {"2.5", "1.1"}
                            finally:
                                await quotes.aclose()
                            assert market.manager.active_stream_count == 0
                            assert len(market.sockets) == 1 and market.sockets[0].closed and not market.sockets[0].symbols
                            history_query = OptionHistoryRequest(**dataclass_to_payload(native_scope), bindings=tuple(item.binding for item in qualified.results),
                                feed="provider_native", purpose="RESEARCH", max_age_ms=1000, max_leg_skew_ms=1000, data_kind="BAR",
                                time_from="2026-10-06T14:00:00Z", time_to="2026-10-06T14:01:00Z", adjustment="raw", cursor=None, limit=1)
                            first = await market.client.history(target, history_query)
                            second = await market.client.history(target, replace(history_query, cursor=first.next_cursor))
                            assert not first.complete and second.complete and first.coverage == second.coverage == "PARTIAL"
                            assert {first.bars[0].canonical_id, second.bars[0].canonical_id} == {leg.contract.contract_id for leg in spec.legs}
                            assert first.bars[0].open == "1.123456789012"
                            trades = await market.client.history(target, replace(history_query, data_kind="TRADE"))
                            assert trades.complete and not trades.bars and trades.trades[0].contracts == 2 and trades.trades[0].price == "1.15"
                            permissions = await market.account_runner.option_account_permissions(native_scope)
                            assert permissions.approval_level == "3" and permissions.approval_status == "ALLOWED" and permissions.trading_entitlement == "ALLOWED"
                            assert permissions.data_entitlement == "UNKNOWN" and permissions.lifecycle_support == "UNKNOWN"
                            orders_app.state.option_group_service.runner = market.orders_runner
                            account = OptionAccountClient("http://account", service_token=tokens["risk"], client=account_http)
                            orders_app.state.option_lifecycle_service = OptionLifecycleAllocationService(orders_app.state.option_ownership_service,
                                OptionAccountClient("http://account", service_token=tokens["orders"], client=account_http))
                            orders_app.state.option_terminal_service = OptionTerminalService(orders_app.state.option_ownership_service,
                                account=OptionAccountClient("http://account", service_token=tokens["orders"], client=account_http))
                            emergency = OptionEmergencyService(orders_app.state.option_group_service,
                                ownership=orders_app.state.option_ownership_service, terminal=orders_app.state.option_terminal_service,
                                collector=orders_app.state.option_journal_collector, market=market.client)
                            orders_app.state.option_emergency_service = emergency
                            orders_app.state.option_group_service.emergency = emergency
                            guardian = OptionGuardian(repository, orders=orders, account=account, market=market.client, instance_id="guardian")
                            inbox = OptionEventInbox(order_sessions)
                            async def consume_native_orders():
                                # This fixture retains raw delivery in memory;
                                # apply the actual codec and Orders transaction.
                                for event in market.native.raw_events:
                                    receipt = await inbox.receive(target, source=event.source,
                                        raw_payload=event.raw_payload, native_event_id=event.native_event_id)
                                    facts = native_event_facts(await market.native.decode_option_event(event, market.native.resolve))
                                    await inbox.stage(target, receipt["receipt_id"], facts)
                                    result = await inbox.apply(target, receipt["receipt_id"])
                                    assert result["processing_state"] == "APPLIED"
                            risk_app.state.option_guardian = guardian
                            risk_app.state.exposure_service = ExposureService(exposure, account=account, certified_sources={})
                            collector = ExposureAccountCollector(risk_app.state.exposure_service)
                            # Account activation/limits remain explicit fixtures;
                            # the production collector now supplies all funds and checkpoints.
                            async with sessions() as session:
                                await session.execute("UPDATE account_exposure_budget SET bp_limit_cash=8000,max_open_risk_cash=8000 WHERE account_key=:key",
                                    {"key": scope.key})
                            async def refresh_budget(*, refresh=False):
                                await collector.collect(target, refresh=refresh)
                            assert await collector.run_once() == 1
                            async with sessions() as session:
                                budget_proof = (await session.execute("SELECT * FROM account_exposure_budget WHERE account_key=:key",
                                    {"key": scope.key})).mappings().one()
                            assert budget_proof["account_evidence_hash"] and budget_proof["snapshot_id"] != budget_proof["broker_snapshot_id"]
                            # Session clock and certified capital/fee bounds
                            # remain explicit fixtures. Greeks pass through the native adapter; Risk computes the
                            # decision and creates the claim through real HTTP.
                            class EntryMarket:
                                async def snapshot(self, query):
                                    observed = await market.client.snapshot(query)
                                    assert len(observed.native_greeks) == len(observed.quotes)
                                    for raw_greeks in observed.native_greeks:
                                        assert raw_greeks['provider'] == 'ALPACA' and raw_greeks['units'] == 'PER_SHARE_PER_VOL_POINT_PER_DAY'
                                        assert raw_greeks['inputs_asof'] is None and raw_greeks['model_version'] is None
                                        retained = json.loads(raw_greeks['raw_json'])
                                        assert retained['greeks']['delta'] == '0.55' and retained['impliedVolatility'] == '0.25'
                                        assert retained['response_hash'] and retained['feed'] == observed.feed
                                    assert all((q.delta, q.gamma, q.vega_per_vol_point, q.theta_per_day, q.iv_decimal)
                                        == ("0.55", "0.01", "0.2", "-0.1", "0.25")
                                        and q.greeks_source == "PROVIDER_MODEL"
                                        and utc_datetime(q.greeks_as_of) == utc_datetime(next(raw['observed_at']
                                            for raw in observed.native_greeks if raw['canonical_id'] == q.contract_id))
                                        for q in observed.quotes)
                                    return observed
                                async def model_inputs(self, query):
                                    return await market.client.model_inputs(query)

                                async def calendar(self, query):
                                    observed = await market.client.calendar(query)
                                    wire = observed.model_dump(mode="json")
                                    current = datetime.now(timezone.utc)
                                    exercise = min(current + timedelta(hours=2), current.astimezone(ZoneInfo('America/New_York'))
                                        .replace(hour=23, minute=59, second=59, microsecond=999999).astimezone(timezone.utc))
                                    wire["calendar"]["revision"] = "fixture-entry-session"
                                    for row in wire["calendar"]["sessions"]:
                                        row.update(session_open_at=utc_string(current - timedelta(hours=1)),
                                            session_close_at=utc_string(current + timedelta(hours=2)),
                                            broker_entry_cutoff_at=utc_string(current + timedelta(hours=2)),
                                            broker_close_cutoff_at=utc_string(current + timedelta(hours=2)),
                                            exercise_cutoff_at=utc_string(exercise))
                                    wire["due_at"], wire["entry_deadline"], wire["reason_codes"] = calendar_deadlines(query,
                                        option_from_payload(OptionCalendar, wire["calendar"]), wire["capability_status"])
                                    wire["evidence_hash"] = digest({key: value for key, value in wire.items() if key != "evidence_hash"})
                                    return OptionMarketCalendarEvidence.model_validate(wire)
                            guardian.market = EntryMarket()
                            policy = dict(account=scope.model_dump(), policy_id="fixture-entry-bounds", revision=1,
                                source_ref="fixture-certified-funding", certification="PAPER_CERTIFIED",
                                underlying="SPY", structure="CALL_DEBIT_VERTICAL",
                                expiry_from=spec.legs[0].contract.expiry, expiry_through=spec.legs[0].contract.expiry,
                                strike_min=min((leg.contract.strike for leg in spec.legs)),
                                strike_max=max((leg.contract.strike for leg in spec.legs)),
                                max_groups=2, max_attempts=2, max_abs_entry_price="2",
                                required_cash_per_group="160", required_buying_power_per_group="160",
                                incremental_risk_cash_per_group="160", assignment_cash_per_group="0",
                                opening_fee_fixed_cash="0", opening_fee_per_contract="0.65",
                                closing_fee_fixed_cash="0", closing_fee_per_contract="0.65",
                                as_of=utc_string(datetime.now(timezone.utc) - timedelta(seconds=1)), expires_at=utc_string(datetime.now(timezone.utc) + timedelta(minutes=5)))
                            class EntryPolicies(OptionEntryPolicies):
                                refreshed_replacement = None

                                async def policy(self, request):
                                    if request.replacement is not None and self.refreshed_replacement != request.command_id:
                                        # The production budget-source integration remains separate.
                                        await refresh_budget()
                                        self.refreshed_replacement = request.command_id
                                    return await super().policy(request)
                            policies = EntryPolicies(rules=[policy])
                            await policies.initialize(sessions)
                            risk_app.state.option_entry_service = OptionEntryService(guardian, policies=policies)
                            entry_request = OptionEntryRequest(context=target, command_id="entry-" + str(uuid4()), round_id=command.order_group.round_id,
                                order_group_id=command.order_group.order_group_id, intent_id=command.order_group.intent_id, spec=spec)
                            entry_client = OptionEntryClient("http://risk", service_token=tokens["options"], client=risk_http)
                            # Check original startup readiness on this same
                            # opening, before any claim/native order exists.
                            guardian.require_worker_readiness = True
                            disabled = await entry_client.evaluate(entry_request)
                            assert not disabled.allowed and disabled.reasons == ["GUARDIAN_NOT_RUNNING"]
                            with pytest.raises(OptionDomainError, match="running Guardian"):
                                await entry_client.prepare(entry_request)
                            assert await exposure.get(scope, option_reservation_id(target, entry_request.command_id)) is None
                            assert not (await risk_http.get('/healthz')).json()['options_guardian_workers_ready']
                            from tests.options_change_fixture import MemoryChangeSignals
                            guardian.signals, guardian.pubsub = MemoryChangeSignals(), market.bus
                            guardian.start()
                            try:
                                await asyncio.wait_for(guardian._runtime.ready.wait(), 5)
                                assert (await risk_http.get('/healthz')).json()['options_guardian_workers_ready']
                                decision = await entry_client.evaluate(entry_request)
                            finally:
                                await guardian.stop()
                            assert not (await risk_http.get('/healthz')).json()['options_guardian_workers_ready']
                            disabled = await entry_client.evaluate(entry_request)
                            assert not disabled.allowed and disabled.reasons == ["GUARDIAN_NOT_RUNNING"]
                            # Retain the fixture's explicit scheduling for its
                            # existing recovery/unknown-send checkpoints. The
                            # production Risk factory always requires workers.
                            guardian.require_worker_readiness = False
                            assert not (await orders_http.get('/healthz')).json()['options_dispatch_workers_ready']
                            assert decision.allowed, decision.reasons
                            async with sessions() as session:
                                definition = (await session.execute("SELECT definition_hash,definition FROM option_entry_policy_definition WHERE account_key=:key",
                                    {"key": scope.key})).mappings().one()
                            assert decision.evidence.policy.source_ref == "policy_" + definition["definition_hash"]
                            assert definition["definition_hash"] == digest(policies.rules[0].model_dump(mode="json"))
                            assert decision.evidence.metrics.max_loss_cash == "305.2" and decision.evidence.metrics.required_buying_power == "320"
                            assert await exposure.get(scope, option_reservation_id(target, entry_request.command_id)) is None
                            # Cancel an accepted opening before its native send,
                            # then start the ordinary trading round below.
                            options = OptionOrdersClient("http://orders", service_token=tokens["options"], client=orders_http)
                            unaccepted_entry = copy(entry_request, command_id="unaccepted-" + str(uuid4()),
                                round_id=entry_request.round_id + "-unaccepted", order_group_id=entry_request.order_group_id + "-unaccepted",
                                intent_id=entry_request.intent_id + "-unaccepted")
                            unaccepted = await entry_client.prepare(unaccepted_entry)
                            unaccepted_command = unaccepted.protection.entry_authorization.command
                            # The prepared command expires without ever reaching
                            # Orders. The normal Guardian loop must fence intake.
                            delay = max(0, (utc_datetime(unaccepted_command.expires_at) - datetime.now(timezone.utc)).total_seconds())
                            await asyncio.sleep(delay + 0.02)
                            await guardian.heartbeat(await repository.get(unaccepted.protection.session.protection_session_id, target))
                            await guardian.observe_once()
                            closed_preparation = await repository.get(unaccepted.protection.session.protection_session_id, target)
                            assert closed_preparation.session.status == "CLOSED", closed_preparation.health_reasons
                            assert closed_preparation.close_reason == "CANCELED_BEFORE_OPEN"
                            assert closed_preparation.terminal_receipt.request.unaccepted_command == unaccepted_command
                            assert closed_preparation.terminal_receipt.terminal_groups == []
                            with pytest.raises(OptionDomainError, match="PROTECTION_CLOSED"):
                                await options.submit_group(unaccepted_command)
                            with pytest.raises(OptionDomainError, match="ORDER_GROUP_NOT_FOUND"):
                                await groups.details(target, unaccepted_command.order_group.order_group_id)
                            assert (await exposure.get(scope, unaccepted_command.order_group.reservation_id))["status"] == "RELEASED"
                            assert not market.native.submitted and not market.native.cancellations
                            await refresh_budget()
                            # The existing successful round now enters through
                            # actual Local create/preview/confirm/start HTTP.
                            local_repository = LocalOptionsRepository(sessions)
                            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                            signing_key = Ed25519PrivateKey.generate()
                            verifier = SelectionExchangeVerifier(ExchangeAudience("fixture-tenant", "fixture-instance", "PAPER", "fixture-paper"),
                                {"fixture-key": TrustedExchangeKey("fixture-studio", signing_key.public_key())})
                            paper_feed = os.getenv('ATI_OPTIONS_TEST_PAPER_FEED') or 'OPRA'
                            imports = LocalImportService(local_repository, verifier=verifier, guard=guard, feed=paper_feed,
                                market=OptionMarketClient("http://market", service_token=tokens["options"], client=market.client._client))
                            local = LocalOptionsService(local_repository, risk=entry_client, orders=options, guard=guard,
                                protection=OptionProtectionClient("http://risk", service_token=tokens["options"], client=risk_http), imports=imports,
                                market=imports.market, feed=paper_feed, market_pubsub=market.bus,
                                account=OptionAccountClient('http://account',service_token=tokens['options'],client=account_http))
                            subject = spec.confirmation.confirmed_by
                            api_local = local
                            app = local_options_app(local, jwt_secret="local-fixture-only", worker_enabled=False)
                            authorization = create_access_token(subject, secret="local-fixture-only", expire_minutes=5)
                            async with options_http_client(app, "http://options",
                                    headers={"Authorization": "Bearer " + authorization}) as local_http:
                                selection_wire = json.loads((ROOT / "packages/ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json").read_text())["selection"]
                                # Existing synthetic fills use a fixed historical effective_at;
                                # freeze the selection before that fixture execution time.
                                selection_wire.update(selection_id="selection_" + str(uuid4()), legs=[leg.model_dump(mode="json") for leg in spec.legs],
                                    created_at=utc_string(utc_datetime(execution(command).effective_at) - timedelta(minutes=1)), target_at=None, view=None)
                                selection_wire["content_hash"] = content_hash("OptionSelection", selection_wire)
                                selection = OptionSelection.model_validate(selection_wire)
                                issued = datetime.now(timezone.utc)
                                bundle_wire = dict(schema="options.exchange/1.0", kind="SELECTION_BUNDLE", bundle_id="bundle_" + str(uuid4()),
                                    iss="fixture-studio", aud="fixture-paper", tenant_id="fixture-tenant", instance_id="fixture-instance", environment="PAPER",
                                    jti=str(uuid4()), iat=int(issued.timestamp()), nbf=int(issued.timestamp()), exp=int(issued.timestamp()) + 600,
                                    payload_hash="0" * 64, selections=[selection.model_dump(mode="json", by_alias=True)],
                                    rights=dict(license_reference="fixture-license", purpose="LOCAL_REVIEW", exported_fields=["selections"],
                                        retain_until=utc_string(issued + timedelta(hours=1)), raw_market_data_included=False))
                                bundle_wire["payload_hash"] = content_hash("SelectionBundlePayload", bundle_wire)
                                signed = sign_selection_bundle(SelectionBundlePayload.model_validate(bundle_wire), private_key=signing_key,
                                    kid="fixture-key", request_id="fixture-import")
                                from ati_shared_sdk.common.options.exchange_client import OptionExchangeClient
                                from src.options_service.exchange_pull import LocalInboxPuller
                                from src.options_service.events import LocalReceiptDelivery
                                delivered_receipts, downloads, research_consents, research_batches = [], [], [], []
                                if os.environ.get('ATI_OPTIONS_CLOUD_LOCAL_PEER_TEST', '').lower() == 'true':
                                    from tests.options_cloud_peer_fixture import CloudFlowPeer
                                    from ati_shared_sdk.common.options.exchange import SelectionEnvelope
                                    cloud_peer = await CloudFlowPeer.start(bundle_wire, signing_key, subject)
                                    signed = SelectionEnvelope.model_validate(cloud_peer.envelope)
                                async def paired_exchange(request):
                                    assert request.headers["authorization"] == "Bearer fixture-pairing-only"
                                    from ati_shared_sdk.common.options.research_exchange import ResearchConsent, ResearchBatch
                                    if request.url.path == "/strategy-studio/options/v1/exchange/consent":
                                        consent = ResearchConsent.model_validate(json.loads(request.content))
                                        research_consents.append(consent)
                                        return httpx.Response(200, json=dict(instance_id=consent.instance_id, environment=consent.environment,
                                            revision=consent.revision, content_hash=digest(consent.model_dump(mode="json")), status="ACCEPTED"))
                                    if request.url.path == "/strategy-studio/options/v1/exchange/execution-samples":
                                        batch = ResearchBatch.model_validate(json.loads(request.content))
                                        assert research_consents[-1].enabled and batch.consent_ref.revision == research_consents[-1].revision
                                        research_batches.append(batch)
                                        return httpx.Response(200, json=dict(batch_id=batch.batch_id, digest=batch.digest,
                                            results=[dict(instance_id=event.sample.instance_id, source_event_id=event.sample.source_event_id,
                                                revision=event.sample.revision, content_hash=event.sample.content_hash, status="ACCEPTED",
                                                projection_revision=event.sample.revision, committed_at=utc_string(datetime.now(timezone.utc))) for event in batch.events]))
                                    base = "/strategy-studio/options/v1/exchange/bundles"
                                    if request.method == "GET" and request.url.path == base:
                                        return httpx.Response(200, json={"items": [dict(bundle_id=bundle_wire["bundle_id"],
                                            instance_id="fixture-instance", environment="PAPER", state="AVAILABLE", resource_version=1,
                                            payload_hash=bundle_wire["payload_hash"], expires_at=utc_string(issued + timedelta(seconds=600)), error_code=None)],
                                            "next_cursor": None, "as_of": utc_string(datetime.now(timezone.utc)), "projection_revision": 1})
                                    if request.method == "GET" and request.url.path == base + "/" + bundle_wire["bundle_id"]:
                                        downloads.append(bundle_wire["bundle_id"])
                                        return httpx.Response(200, json=signed.model_dump(mode="json"))
                                    assert request.method == "POST" and request.url.path == "/strategy-studio/options/v1/exchange/receipts"
                                    received = json.loads(request.content)
                                    assert received["bundle_id"] == bundle_wire["bundle_id"]
                                    delivered_receipts.append(received)
                                    return httpx.Response(200, json={"receipt_id": received["receipt_id"],
                                        "revision": received["revision"], "content_hash": received["content_hash"], "status": "ACCEPTED"})
                                peer_http = httpx.AsyncClient(transport=cloud_peer.transport(paired_exchange) if cloud_peer else httpx.MockTransport(paired_exchange))
                                exchange = OptionExchangeClient("http://paired-studio", pairing_token="fixture-pairing-only", client=peer_http)
                                local.inbox_pull = LocalInboxPuller(local_repository, imports, exchange, subject)
                                await local.run_once()
                                inbox_page = (await local_http.get("/options-api/v1/imports", params={"limit": 1})).json()
                                assert len(inbox_page["items"]) == 1 and inbox_page["next_cursor"] is None
                                assert set(inbox_page["items"][0]) == {"import_id", "status", "resource_version", "created_at",
                                    "environment", "execution_target", "underlying", "bundle_id", "selection_count"}
                                inbox_filters = {"underlying": "SPY", "environment": "PAPER", "status": "RECEIVED"}
                                filtered_inbox = await local_http.get("/options-api/v1/imports", params=inbox_filters)
                                assert filtered_inbox.status_code == 200 and len(filtered_inbox.json()["items"]) == 1
                                assert not (await local_http.get("/options-api/v1/imports", params={"account_id": target.account_id})).json()["items"]
                                inbox_export = await local_http.get("/options-api/v1/imports/export", params=inbox_filters)
                                assert inbox_export.status_code == 200 and inbox_export.headers["x-options-row-count"] == "1"
                                assert "envelope" not in inbox_export.text and "review" not in inbox_export.text
                                assert not (await local_http.get("/options-api/v1/imports", params={"underlying": "QQQ"})).json()["items"]
                                import_path = "/options-api/v1/imports/" + inbox_page["items"][0]["import_id"]
                                received = (await local_http.get(import_path)).json()
                                assert received["status"] == "RECEIVED" and received["context"] is None and received["review"] is None
                                assert not market.native.submitted
                                # Poller reconstruction and another page do not
                                # duplicate downloads, inbox rows or receipts.
                                async with sessions() as session:
                                    await session.execute("UPDATE option_local_exchange_pull SET next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope",
                                        {"scope": local.inbox_pull.scope})
                                local.inbox_pull = LocalInboxPuller(LocalOptionsRepository(sessions), imports, exchange, subject)
                                await local.run_once()
                                assert downloads == [bundle_wire["bundle_id"]]
                                received_import = await local_http.post("/options-api/v1/imports", headers={"Idempotency-Key": "receive-import"},
                                    json={"envelope": signed.model_dump(mode="json")})
                                assert received_import.status_code == 202 and received_import.json()["status_url"] == import_path
                                current_context = (await local_http.get("/options-api/v1/execution-context")).json()
                                assert current_context["execution_target"] == target.model_dump(mode="json")
                                review_requested = await local_http.post(import_path + "/review", headers={"Idempotency-Key": "review-import"},
                                    json={"context": target.model_dump(mode="json"), "expected_version": received["resource_version"]})
                                assert review_requested.status_code == 202, review_requested.text
                                await local.run_once()
                                reviewed_import = (await local_http.get(import_path)).json()
                                assert reviewed_import["status"] == "REVIEWED", reviewed_import
                                import_review = reviewed_import["review"]
                                assert import_review["items"][0]["quotes"]["complete"]
                                accepted_body = {"context": target.model_dump(mode="json"), "expected_version": reviewed_import["resource_version"],
                                    "review_version": import_review["review_version"], "review_hash": import_review["review_hash"], "item_ids": [selection.selection_id]}
                                accept_path = received_import.json()["status_url"] + "/accept"
                                accepted_import = await local_http.post(accept_path, headers={"Idempotency-Key": "accept-import"}, json=accepted_body)
                                assert accepted_import.status_code == 200, accepted_import.text
                                assert (await local_http.post(accept_path, headers={"Idempotency-Key": "accept-import"}, json=accepted_body)).json() == accepted_import.json()
                                imported_receipt = accepted_import.json()
                                assert imported_receipt["results"][0]["status"] == "ACCEPTED_AS_DRAFT"
                                spec = copy(spec, basket_id=imported_receipt["results"][0]["basket_id"], selection_hash=selection.content_hash)
                                path = "/options-api/v1/baskets/" + spec.basket_id
                                accepted_inbox = await local_http.get("/options-api/v1/imports", params={
                                    "basket_id": spec.basket_id, "account_id": target.account_id, "status": "ACCEPTED"})
                                assert accepted_inbox.status_code == 200 and len(accepted_inbox.json()["items"]) == 1, accepted_inbox.text
                                draft = (await local_http.get(path)).json()
                                assert draft["status"] == "DRAFT" and draft["plan"] is None
                                # The same user can discover the imported basket
                                # through the workbench, without fetching its spec.
                                spare_id = spec.basket_id + "-draft"
                                created = await local_http.post("/options-api/v1/baskets", headers={"Idempotency-Key": "workbench-draft"},
                                    json={"basket_id": spare_id, "execution_target": target.model_dump(mode="json")})
                                assert created.status_code == 201, created.text
                                first_page = (await local_http.get("/options-api/v1/baskets", params={"limit": 1})).json()
                                assert first_page["next_cursor"] and len(first_page["items"]) == 1
                                second_page = (await local_http.get("/options-api/v1/baskets", params={"limit": 1, "cursor": first_page["next_cursor"]})).json()
                                assert second_page["next_cursor"] is None
                                assert {item["basket_id"] for item in first_page["items"] + second_page["items"]} == {spec.basket_id, spare_id}
                                assert all("spec" not in item and "draft" not in item and "origin" not in item for item in first_page["items"] + second_page["items"])
                                filtered = (await local_http.get("/options-api/v1/baskets", params={"underlying": spec.legs[0].contract.underlying})).json()
                                assert [item["basket_id"] for item in filtered["items"]] == [spec.basket_id]
                                foreign = create_access_token(subject + "-other", secret="local-fixture-only", expire_minutes=5)
                                assert (await local_http.get("/options-api/v1/baskets", headers={"Authorization": "Bearer " + foreign})).json()["items"] == []
                                assert draft["origin"]["selection"] == selection.model_dump(mode="json", by_alias=True)
                                capability_view = await local_http.get('/options-api/v1/accounts/current')
                                assert capability_view.status_code == 200, capability_view.text
                                observed = capability_view.json()
                                assert observed['execution_target'] == target.model_dump(mode='json')
                                assert observed['account']['state'] == observed['adapter']['state'] == 'CURRENT'
                                assert observed['account']['evidence']['approval_status'] == 'ALLOWED'
                                assert observed['adapter']['evidence']['adapter_version'] and observed['structures']
                                assert observed['entry_authorized'] is False and not market.native.submitted
                                async with sessions() as session:
                                    outbox = (await session.execute("SELECT event_id FROM option_local_outbox WHERE event_id=:id", {"id": imported_receipt["receipt_id"]})).mappings().first()
                                    assert outbox is not None
                                assert not market.native.submitted
                                # The same paired transport returns all three
                                # durable receipts; reconstruction retains ACKs.
                                delivery = LocalReceiptDelivery(local_repository, exchange)
                                await delivery.run_once()
                                await LocalReceiptDelivery(LocalOptionsRepository(sessions), exchange).run_once()
                                assert [item["results"][0]["status"] for item in delivered_receipts] == ["RECEIVED", "REVIEWED", "ACCEPTED_AS_DRAFT"]
                                assert delivered_receipts[-1] == imported_receipt
                                assert [item["revision"] for item in delivered_receipts] == [1, 2, 3]
                                await peer_http.aclose()
                                local.inbox_pull = None
                                feed = (await local_http.get("/options-api/v1/events", params={"limit": 2})).json()
                                assert len(feed["items"]) == 2
                                assert (await local_http.get("/options-api/v1/events", params={"limit": 2})).json()["items"] == feed["items"]
                                following = (await local_http.get("/options-api/v1/events", params={"cursor": feed["next_cursor"], "limit": 200})).json()
                                assert all(item["sequence"] > feed["next_cursor"] for item in following["items"])
                                assert any(item["event"]["event_type"] == "import.command.accept" for item in following["items"])
                                draft_body = {"expected_version": 1, "spec": spec.model_dump(mode="json"),
                                    "adverse_buffer": "0", "total_fee_bound_cash": "5.2",
                                    "price_inputs": [{"leg_id": leg.leg_id, "selected_source": "MANUAL",
                                        "manual_price": "2.6" if leg.ratio > 0 else "1.1", "override_reason": "user premium limit"}
                                        for leg in spec.legs]}
                                preferences_body = {key: draft_body[key] for key in ("expected_version", "price_inputs", "adverse_buffer", "total_fee_bound_cash")}
                                preferences_body.update({key: draft_body["spec"][key] for key in ("groups", "entry_policy", "order_policy", "risk_policy", "exit_policy")})
                                saved_draft = await local_http.post(path + "/preferences", headers={"Idempotency-Key": "draft"}, json=preferences_body)
                                assert saved_draft.status_code == 200, saved_draft.text
                                assert saved_draft.json()["spec"]["legs"] == selection_wire["legs"]
                                assert saved_draft.json()["spec"]["selection_hash"] == selection.content_hash
                                assert (await local_http.post(path + "/preferences", headers={"Idempotency-Key": "draft"}, json=preferences_body)).json() == saved_draft.json()
                                from ati_shared_sdk.common.options.template_exchange import TemplatePackage,sign_template_package
                                definition=dict(schema='option.pricing-template/v1',algorithm_version='quote-boundary/1',
                                    economic_hypothesis='Explicit quote defaults',falsification_conditions=['Quotes missing'],underlying_scope=['SPY'],
                                    required_data=['CONTRACT_MASTER','QUOTE'],editable_parameters=['adverse_buffer'],
                                    defaults=dict(adverse_buffer='0',order_policy=dict(saved_draft.json()['spec']['order_policy'],max_adverse_slippage='0')))
                                issued=int(datetime.now(timezone.utc).timestamp())
                                package=TemplatePackage.model_validate(dict(schema='option.template-package/v1',iss='fixture-studio',aud='fixture-paper',
                                    tenant_id='fixture-tenant',instance_id='fixture-instance',environment='PAPER',jti='template-'+str(uuid4()),
                                    iat=issued,nbf=issued,exp=issued+600,template_id='pricing-'+str(uuid4()),version=1,name='Installed quote defaults',
                                    content_hash=digest(dict(kind='PRICING',definition=definition)),definition=definition,certification='RESEARCH_ONLY',publication=dict(review_note='Fixture review')))
                                template_body=dict(envelope=sign_template_package(package,private_key=signing_key,kid='fixture-key').model_dump(mode='json'))
                                install_path='/options-api/v1/templates/install'
                                assert (await local_http.post(install_path,json=template_body,headers={'Idempotency-Key':'install'})).status_code == 403
                                admin=create_access_token(subject,roles=['admin'],secret='local-fixture-only',expire_minutes=5)
                                install_headers={'Authorization':'Bearer '+admin,'Idempotency-Key':'install'}
                                installed_result=await local_http.post(install_path,json=template_body,headers=install_headers)
                                assert installed_result.status_code == 202,installed_result.text
                                assert (await local_http.post(install_path,json=template_body,headers=install_headers)).json()==installed_result.json()
                                assert installed_result.json()['certification']=='RESEARCH_ONLY' and not market.native.submitted
                                first_rules=await local_http.get('/options-api/v1/templates/installed',params={'limit':1})
                                assert first_rules.status_code==200,first_rules.text
                                assert [item['template_id'] for item in first_rules.json()['items']]==['T01']
                                from ati_shared_sdk.common.options.plan_profiles import PLAN_PROFILES,profile_pin
                                all_rules=list(first_rules.json()['items']);rule_cursor=first_rules.json()['next_cursor'];seen_cursors=set()
                                while rule_cursor:
                                    assert rule_cursor not in seen_cursors
                                    seen_cursors.add(rule_cursor)
                                    next_rules=await local_http.get('/options-api/v1/templates/installed',params={'limit':1,'cursor':rule_cursor})
                                    assert next_rules.status_code==200 and len(next_rules.json()['items'])==1,next_rules.text
                                    all_rules.extend(next_rules.json()['items']);rule_cursor=next_rules.json()['next_cursor']
                                expected_rules={'T01',package.template_id,*(profile_pin(key)['template_id'] for key in PLAN_PROFILES)}
                                assert {item['template_id'] for item in all_rules}==expected_rules and len(all_rules)==len(expected_rules)
                                assert not market.native.submitted
                                template_filters={'template_id':package.template_id,'template_version':1,'kind':'PRICING','underlying':'SPY','status':'INSTALLED'}
                                filtered_rules=await local_http.get('/options-api/v1/templates/installed',params=template_filters)
                                assert filtered_rules.status_code==200,filtered_rules.text
                                assert [item['template_id'] for item in filtered_rules.json()['items']]==[package.template_id]
                                changed_rules=await local_http.get('/options-api/v1/templates/installed',params={**template_filters,'cursor':first_rules.json()['next_cursor']})
                                assert changed_rules.status_code==422 and 'TEMPLATE_CURSOR_INVALID' in changed_rules.text
                                installed_today=await local_http.get('/options-api/v1/templates/installed',params={'from_date':datetime.now(timezone.utc).date().isoformat()})
                                assert [item['template_id'] for item in installed_today.json()['items']]==[package.template_id]
                                unused_rules=await local_http.get('/options-api/v1/templates/installed',params={'account_id':target.account_id})
                                assert unused_rules.json()['items']==[]
                                rules_csv=await local_http.get('/options-api/v1/templates/installed/export',params=template_filters)
                                assert rules_csv.status_code==200,rules_csv.text
                                assert rules_csv.headers['x-options-row-count']=='1' and rules_csv.headers['cache-control']=='no-store'
                                import csv
                                import io
                                exported_rules=list(csv.DictReader(io.StringIO(rules_csv.text.lstrip('\ufeff'))))
                                assert len(exported_rules)==1 and exported_rules[0]['template_id']==package.template_id
                                assert json.loads(exported_rules[0]['report_filters'])==filtered_rules.json()['filters']
                                async with sessions() as session:
                                    proof=(await session.execute('SELECT source_envelope,source_envelope_hash FROM option_local_template WHERE subject=:subject AND template_id=:id',dict(subject=subject,id=package.template_id))).mappings().one()
                                    from src.options_service.repository import checked as checked_template_proof
                                    assert checked_template_proof(proof['source_envelope'],proof['source_envelope_hash'])==template_body['envelope']
                                if os.getenv('ATI_OPTIONS_TEMPLATE_INSTALL_FLOW_ONLY') == 'true':
                                    assert not market.native.submitted
                                    print('M4_TEMPLATE original signed install: bounded first page, remaining version, zero native submissions')
                                    return
                                # Same basket/templates stage: research model packages are
                                # installable but cannot be applied to executable drafts.
                                model_packages={}
                                for kind,terms in [('T03',dict(threshold=dict(level='600',direction='AT_OR_ABOVE',
                                        valid_from=spec.entry_policy.valid_from,valid_until=spec.entry_policy.entry_deadline))),
                                        ('T05',dict(profit_cap=dict(target_prices=['603'],iv_shift_decimal='0',minimum_profit_cash='10',
                                            round_trip_fee_bound_cash='4',exit_spread_bound_cash='2',cash_basis='TOTAL_GROUPS')))]:
                                    model_definition=dict(definition,algorithm_version='model-pricing/1',editable_parameters=[],
                                        required_data=['CONTRACT_MASTER','QUOTE','RATES','DIVIDENDS','CALENDAR'],
                                        defaults=dict(definition['defaults'],proposal_kind=kind,model_version='american_escrowed_crr.v1',**terms))
                                    model_package=TemplatePackage.model_validate(dict(package.model_dump(mode='json',by_alias=True),
                                        jti='model-'+str(uuid4()),template_id='model-'+kind+'-'+str(uuid4()),name=kind+' research',
                                        definition=model_definition,content_hash=digest(dict(kind='PRICING',definition=model_definition))))
                                    model_packages[kind]=model_package
                                    model_body=dict(envelope=sign_template_package(model_package,private_key=signing_key,kid='fixture-key').model_dump(mode='json'))
                                    model_installed=await local_http.post(install_path,json=model_body,
                                        headers=dict(install_headers,**{'Idempotency-Key':'install-'+kind}))
                                    assert model_installed.status_code==202,model_installed.text
                                    model_detail=(await local_http.get('/options-api/v1/templates/installed/'+model_package.template_id+'/1')).json()
                                    assert model_detail['execution_available'] is True
                                    assert model_detail['reason_codes']==[]
                                    denied_model=await local_http.post(path+'/templates/apply',json=dict(expected_version=2,pin=model_package.pin(),parameters={}),
                                        headers={'Idempotency-Key':'apply-'+kind})
                                    assert denied_model.json()['error']['code']=='MODEL_POLICY_REQUIRED',denied_model.text
                                    denied_draft=await local_http.post(path+'/draft',json=dict(draft_body,expected_version=2,
                                        spec=dict(saved_draft.json()['spec'],template_pins=[model_package.pin()])),
                                        headers={'Idempotency-Key':'draft-'+kind})
                                    assert denied_draft.json()['error']['code']=='MODEL_POLICY_REQUIRED',denied_draft.text
                                    assert not market.native.submitted
                                apply_body=dict(expected_version=2,pin=package.pin(),parameters={'adverse_buffer':'0'})
                                applied=await local_http.post(path+'/templates/apply',json=apply_body,headers={'Idempotency-Key':'apply-template'})
                                assert applied.status_code == 202,applied.text
                                assert applied.json()['spec']['template_pins']==[package.pin()]
                                assert (await local_http.post(path+'/templates/apply',json=apply_body,headers={'Idempotency-Key':'apply-template'})).json()==applied.json()
                                template_quote=await local_http.post(path+'/proposals',json=dict(expected_version=3,groups=spec.groups,template_pins=[package.pin()],target_at=None),headers={'Idempotency-Key':'template-quote'})
                                assert template_quote.status_code==202,template_quote.text
                                template_result=(await local_http.get(template_quote.json()['status_url'])).json()['result']
                                assert template_result['variants'][0]['available'], template_result['variants'][0]['reason_codes']
                                assert template_result['variants'][0]['spec']['template_pins']==[package.pin()]
                                # Return to the original explicit custom preferences before
                                # the unchanged open/reprice/close acceptance flow.
                                restored=await local_http.post(path+'/preferences',json=dict(preferences_body,expected_version=3),headers={'Idempotency-Key':'restore-custom'})
                                assert restored.status_code==200 and restored.json()['spec']['template_pins']==[],restored.text
                                proposal_body = {"expected_version": 4, "groups": spec.groups, "template_pins": [], "target_at": None}
                                proposed = await local_http.post(path + "/proposals", headers={"Idempotency-Key": "proposal"}, json=proposal_body)
                                assert proposed.status_code == 202 and proposed.json()["status"] == "SUCCEEDED", proposed.text
                                proposal = (await local_http.get(proposed.json()["status_url"])).json()["result"]
                                variants = {item["variant_id"]: item for item in proposal["variants"]}
                                assert variants["T01"]["available"] and variants["CUSTOM"]["available"], proposal
                                for kind in ("T03", "T05"):
                                    assert not variants[kind]["available"] and variants[kind]["research_only"]
                                    assert variants[kind]["spec"] is None and variants[kind]["entry_signed_limit"] is None
                                    assert "MODEL_INPUT_MISSING" in variants[kind]["reason_codes"]
                                    assert "TARGET_AT_MISSING" in variants[kind]["reason_codes"]
                                assert proposal["variants"][0]["entry_signed_limit"] == "1.5"
                                assert proposal["variants"][0]["spec"]["order_policy"]["max_adverse_slippage"] == "0"
                                assert (await local_http.post(path + "/proposals", headers={"Idempotency-Key": "proposal"}, json=proposal_body)).json() == proposed.json()
                                assert (await local_http.get("/options-api/v1/proposals/" + proposal["proposal_id"])).json() == proposal
                                assert "MODEL_INPUT_MISSING" in proposal["model_evidence"]["reason_codes"]
                                assert "IV_INPUT_UNAVAILABLE" in proposal["price_layers"][0]["b"]["reason_codes"]
                                # Research the same retained basket; no adoption,
                                # confirmation, grant or extra native order occurs.
                                def research_request():
                                    model_at = datetime.now(timezone.utc)
                                    model_time = utc_string(model_at)
                                    model_target = utc_string(model_at + timedelta(minutes=30))
                                    model_expiry = spec.legs[0].contract.expiry + "T20:00:00Z"
                                    model_spot = spec.legs[0].contract.strike
                                    model_inputs = dict(underlying_quote=dict(underlying=spec.legs[0].contract.underlying,
                                        bid=model_spot,ask=model_spot,as_of=model_time,source="SYNTHETIC_DECLARED_RESEARCH"),
                                        valuations=[dict(contract=leg.contract.model_dump(mode="json"), underlying_price=model_spot,
                                            valuation_at=model_time,target_at=model_time,last_trade_at=model_expiry,sigma="0.2",
                                            iv_source="SYNTHETIC_DECLARED_IV",iv_as_of=model_time,
                                            rate_curve=[dict(tenor_seconds=31536000,zero_rate="0.03")],curve_as_of=model_time,
                                            curve_version="synthetic-rate-1",dividends=[],dividend_coverage_complete=True,
                                            dividend_coverage_from=model_time,dividend_coverage_to=model_expiry,
                                            dividend_version="synthetic-dividend-1",calendar_version="synthetic-calendar-1",
                                            tolerance=dict(net_tick="0.01",risk_budget_cash="1000",contract_quantity=spec.groups),
                                            compute_greeks=False) for leg in spec.legs],
                                        threshold=dict(level=model_spot,direction="AT_OR_ABOVE",valid_from=model_time,
                                            valid_until=utc_string(model_at+timedelta(minutes=15))),
                                        profit_cap=dict(target_prices=[str(int(model_spot)+3)],iv_shift_decimal="0",
                                            minimum_profit_cash="10",round_trip_fee_bound_cash="4",exit_spread_bound_cash="2"))
                                    research_body = dict(proposal={**proposal_body,"target_at":model_target},model_inputs=model_inputs)
                                    return research_body
                                if os.getenv("ATI_OPTIONS_UI_TEST_URL"):
                                    from tests.options_workbench_flow import research_proposal_page
                                    async with research_proposal_page(local_http, spec.basket_id) as submit_research:
                                        model_job, research_body = await submit_research(research_request())
                                else:
                                    research_body = research_request()
                                    model_job = await local_http.post(path+"/research-proposals",json=research_body,
                                        headers={"Idempotency-Key":"research-proposal"})
                                model_inputs = research_body["model_inputs"]
                                assert model_job.status_code == 202, model_job.text
                                research = (await local_http.get(model_job.json()["status_url"])).json()["result"]
                                assert research["model_inputs"] == ModelResearchInputs.model_validate(model_inputs).model_dump(mode="json")
                                assert research["model_evidence"]["input_basis"] == "DECLARED_RESEARCH_INPUTS"
                                assert not research["model_evidence"]["execution_authority"]
                                assert all(item["b"]["model_price"] is not None for item in research["price_layers"])
                                research_variants = {item["variant_id"]:item for item in research["variants"]}
                                for kind in ("T03","T05"):
                                    assert research_variants[kind]["calculation_available"], research_variants[kind]
                                    assert not research_variants[kind]["available"] and research_variants[kind]["spec"] is None
                                    assert research_variants[kind]["reason_codes"] == []
                                assert research_variants["T03"]["trigger_met"]
                                assert research_variants["T05"]["calculation"]["groups"] == spec.groups
                                assert (await local_http.post(path+"/research-proposals",json=research_body,
                                    headers={"Idempotency-Key": model_job.request.headers["Idempotency-Key"]})).json() == model_job.json()
                                assert (await local_http.get("/options-api/v1/proposals/"+research["proposal_id"])).json() == research
                                # Same model research terms and fixed basket, now
                                # built server-side from scoped native quotes.
                                from tempfile import TemporaryDirectory
                                from hashlib import sha256
                                from src.options_service.model_inputs import LocalModelSource
                                from src.market_data.model_inputs import ModelReferenceSource
                                from ati_shared_sdk.common.options.account_evidence import account_key
                                from ati_shared_sdk.common.options.canonical import canonical_bytes
                                from datetime import date
                                model_now=datetime.now(timezone.utc)
                                reference_time=utc_string(model_now)
                                expiry_time=model_inputs['valuations'][0]['last_trade_at']
                                shared_document=dict(schema='option.reference-input/v1',provider_connection_id=target.profile_id,
                                    entitlement_scope=account_key(target),underlying='SPY',source_url='https://fixture.invalid/original-reference',
                                    source_revision='original-server-reference-1',checked_at=reference_time,valid_from=reference_time,
                                    valid_to=expiry_time,coverage_complete=True)
                                sessions_calendar=[]
                                day=model_now.astimezone(ZoneInfo('America/New_York')).date()
                                last_day=date.fromisoformat(spec.legs[0].contract.expiry)
                                while day<=last_day:
                                    closed=day.weekday()>=5
                                    sessions_calendar.append(dict(trade_date=day.isoformat(),closed=closed,**({} if closed else
                                        dict(open_at=day.isoformat()+'T13:30:00Z',option_last_trade_at=day.isoformat()+'T20:00:00Z'))))
                                    day+=timedelta(days=1)
                                source_documents=[dict(shared_document,dataset_kind='RATES',rate_as_of=reference_time,
                                    compounding='CONTINUOUS',day_count='ACT_365F',rate_points=[dict(tenor_seconds=31536000,zero_rate='0.03')]),
                                    dict(shared_document,dataset_kind='DIVIDENDS',dividends=[]),
                                    dict(shared_document,dataset_kind='TRADING_CALENDAR',sessions=sessions_calendar)]
                                source_body=canonical_bytes(dict(schema='ati.option.local-model-references.v1',documents=source_documents))
                                with TemporaryDirectory(prefix='ati-original-model-source-') as directory:
                                    source_path=Path(directory)/'references.json';source_path.write_bytes(source_body)
                                    market.service.model_source=ModelReferenceSource(source_path,sha256(source_body).hexdigest())
                                    local.proposals.model_source=LocalModelSource(source_path,sha256(source_body).hexdigest())
                                    server_body=dict(proposal=research_body['proposal'],threshold=model_inputs['threshold'],profit_cap=model_inputs['profit_cap'])
                                    server_job=await local_http.post(path+'/server-research-proposals',json=server_body,
                                        headers={'Idempotency-Key':'original-server-research'})
                                    assert server_job.status_code==202,server_job.text
                                    server_result=(await local_http.get(server_job.json()['status_url'])).json()['result']
                                    assert server_result['model_evidence']['input_basis']=='SERVER_REFERENCES_AND_NATIVE_QUOTES'
                                    assert server_result['model_evidence']['reference_file_sha256']==sha256(source_body).hexdigest()
                                    assert not server_result['model_evidence']['execution_authority']
                                    assert {item['contract']['contract_id'] for item in server_result['model_inputs']['valuations']}=={leg.contract.contract_id for leg in spec.legs}
                                    assert all(item['iv_source'].startswith('BOUNDED_QUOTE_INVERSION:ALPACA:') for item in server_result['model_inputs']['valuations'])
                                    assert server_result['model_inputs']['underlying_quote']['source']=='ALPACA:native_stock_market'
                                    assert all(item['b']['model_price'] is not None for item in server_result['price_layers'])
                                    assert all(not v['available'] and v['spec'] is None for v in server_result['variants'] if v.get('requires_model'))
                                    # Risk's credential reads the same scoped model
                                    # contract independently, without a proposal ID.
                                    from ati_shared_sdk.common.options.model_market import OptionModelInputQuery
                                    independent = await market.client.model_inputs(OptionModelInputQuery(
                                        context=target,legs=spec.legs,bindings=spec.bindings,purpose='ENTRY',feed=local.proposals.feed,
                                        max_age_ms=spec.entry_policy.max_quote_age_ms,max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms,
                                        groups=research_body['proposal']['groups'],risk_budget_cash=spec.risk_policy.max_loss_cash,
                                        expected_reference_sha256=sha256(source_body).hexdigest(),
                                        threshold=model_inputs['threshold'],profit_cap=model_inputs['profit_cap']))
                                    assert independent.source['source_pin']['option_snapshot_hash']==independent.market.snapshot_hash
                                    assert not independent.execution_authority
                                    # Default Local path: Options -> Market ->
                                    # Runner -> this environment's collector.
                                    # Synthetic provider facts only; all service
                                    # auth/HTTP/evidence/model code is real.
                                    from src.market_data.model_inputs import BrokerModelReferenceSource
                                    from ati_shared_sdk.common.options.reference_inputs import OptionReferenceInput
                                    previous_source=market.service.model_source
                                    market.runner_app.state.option_reference_collector=SimpleNamespace(collect=AsyncMock(return_value=dict(
                                        documents=[OptionReferenceInput.model_validate(d).model_dump(mode='json',by_alias=True) for d in source_documents],
                                        provenance=dict(environment='local',research_only=True))))
                                    reference_collector=market.runner_app.state.option_reference_collector
                                    reference_collector.for_adapter=lambda active:reference_collector
                                    market.service.model_source=BrokerModelReferenceSource()
                                    local.proposals.model_source=LocalModelSource()
                                    detail=(await local_http.get(path)).json()
                                    estimated=await local_http.post(path+'/workspace/estimate',headers={'Idempotency-Key':'local-default-model-estimate'},json=dict(
                                        expected_version=detail['resource_version'],scenario=dict(algorithm='current',opinion_enabled=False,
                                            path='none',entry_spot='0',stop_spot='0',target_spot='0',iv_shift_points='0',target_profit_cash='0',target_at=None,entry_at=None),
                                        groups=spec.groups,adverse_buffer='0.03',total_fee_bound_cash='4',risk_budget_cash='1000',include_model=True))
                                    assert estimated.status_code==200,estimated.text
                                    estimated_body=estimated.json()
                                    assert all(layer['b']['model_price'] is not None for layer in estimated_body['price_layers'])
                                    assert estimated_body['model_source']['reference_provenance']['environment']=='local'
                                    assert estimated_body['model_source']['reference_file_sha256'] is None
                                    assert not estimated_body['execution_authority']
                                    market.runner_app.state.option_reference_collector.collect.assert_awaited_once_with(
                                        target.profile_id,account_key(target),'SPY',spec.legs[0].contract.expiry)
                                    market.service.model_source=previous_source
                                    local.proposals.model_source=LocalModelSource(source_path,sha256(source_body).hexdigest())
                                    if os.getenv('ATI_OPTIONS_REFERENCE_FLOW_ONLY') == 'true':
                                        assert not market.native.submitted
                                        print('LOCAL_REFERENCE_FLOW: scoped Runner references, Market IV inversion, retained workspace A/B; zero native submissions')
                                        return
                                    # Same fixed model terms, now independently
                                    # assessed by Risk; no new order or grant.
                                    from decimal import Decimal
                                    from ati_shared_sdk.common.options.models import OptionExecutionSpec
                                    from ati_shared_sdk.common.options.model_entry import OptionModelEntryPolicy
                                    risk_entry=risk_app.state.option_entry_service
                                    for model_kind in ('T03','T05'):
                                        model_spec_wire=spec.model_dump(mode='json')
                                        model_spec_wire['template_pins']=[model_packages[model_kind].pin()]
                                        model_spec_wire['order_policy']['max_adverse_slippage']='0'
                                        model_spec_wire['algorithm_versions']['entry']='option-entry-model-1.0.0'
                                        model_spec=OptionExecutionSpec.model_validate(model_spec_wire)
                                        fixed_policy=OptionModelEntryPolicy(spec_hash=content_hash('OptionExecutionSpec',model_spec.model_dump(mode='json')),
                                            template_pin=model_packages[model_kind].pin(),kind=model_kind,target_at=research_body['proposal']['target_at'],
                                            adverse_buffer='0',**({'threshold':model_inputs['threshold']} if model_kind=='T03' else
                                                {'profit_cap':model_inputs['profit_cap']}))
                                        model_entry=OptionEntryRequest(context=target,command_id='original-model-'+model_kind,
                                            round_id='original-model-'+model_kind,order_group_id='original-model-'+model_kind,
                                            intent_id='original-model-'+model_kind,spec=model_spec,model_policy=fixed_policy)
                                        # Evaluate the same original fixed terms directly;
                                        # there is no installed approval or vendor certificate.
                                        await refresh_budget(refresh=True)
                                        assessed=await entry_client.evaluate(model_entry)
                                        if model_kind=='T03':
                                            # Original threshold is reached, but its
                                            # recalculated cap is below current entry.
                                            assert not assessed.allowed and assessed.reasons==['ENTRY_TRIGGER_NOT_MET']
                                            continue
                                        assert not assessed.allowed and assessed.reasons==['TARGET_FEE_BOUND_TOO_SMALL']
                                        # Original research declared 4 cash; the
                                        # unchanged two-group funding policy needs
                                        # 5.2. User terms must explicitly cover it.
                                        current_fees=await policies.policy(model_entry)
                                        fee_cash=str(Decimal(current_fees.opening_fee_cash)+Decimal(current_fees.closing_fee_cash))
                                        fixed_policy=fixed_policy.model_copy(update={'profit_cap':fixed_policy.profit_cap.model_copy(
                                            update={'round_trip_fee_bound_cash':fee_cash})})
                                        model_entry=model_entry.model_copy(update={'model_policy':fixed_policy,'command_id':model_entry.command_id+'-fees'})
                                        await refresh_budget(refresh=True)
                                        assessed=await entry_client.evaluate(model_entry)
                                        assert assessed.allowed,assessed.model_dump(mode='json')
                                        proof=assessed.evidence
                                        assert proof.request.model_policy==fixed_policy and proof.model.inputs.market==proof.market
                                        assert Decimal(proof.metrics.signed_entry_price)<=Decimal(model_spec.order_policy.entry_signed_limit)
                                        assert proof.model.calculation['entry_signed_limit']==proof.metrics.signed_entry_price
                                        assert utc_datetime(proof.expires_at)<=utc_datetime(proof.model.inputs.expires_at)
                                    # Reuse the original spare manual basket and
                                    # same two-leg financial inputs. Confirm T03,
                                    # wait/recover/cancel without another order.
                                    spare_path='/options-api/v1/baskets/'+spare_id
                                    spare_current=(await local_http.get(spare_path)).json()
                                    spare_spec=copy(spec,basket_id=spare_id)
                                    spare_draft=await local_http.post(spare_path+'/draft',json={**draft_body,
                                        'expected_version':spare_current['resource_version'],'spec':spare_spec.model_dump(mode='json')},
                                        headers={'Idempotency-Key':'original-model-draft'})
                                    assert spare_draft.status_code==200,spare_draft.text
                                    spare_proposal=await local_http.post(spare_path+'/server-research-proposals',json={**server_body,
                                        'proposal':{**server_body['proposal'],'expected_version':spare_draft.json()['resource_version']}},
                                        headers={'Idempotency-Key':'original-model-proposal'})
                                    assert spare_proposal.status_code==202,spare_proposal.text
                                    spare_result=(await local_http.get(spare_proposal.json()['status_url'])).json()['result']
                                    await refresh_budget(refresh=True)
                                    spare_adopt_body=dict(expected_version=spare_draft.json()['resource_version'],
                                        proposal_hash=spare_result['proposal_hash'],variant_id='T03',model_template_pin=model_packages['T03'].pin())
                                    spare_adopt_url=spare_path+'/proposals/'+spare_result['proposal_id']+'/adopt'
                                    spare_adopt=await local_http.post(spare_adopt_url,json=spare_adopt_body,
                                        headers={'Idempotency-Key':'original-model-adopt'})
                                    assert spare_adopt.status_code==200,spare_adopt.text
                                    assert (await local_http.post(spare_adopt_url,json=spare_adopt_body,
                                        headers={'Idempotency-Key':'original-model-adopt'})).json()==spare_adopt.json()
                                    # Refresh does not advance an adopted manual
                                    # model target or turn this read into an order.
                                    retained_quote=await local_http.post(spare_path+'/proposals',json=dict(
                                        expected_version=spare_adopt.json()['resource_version'],groups=spare_spec.groups,
                                        template_pins=spare_adopt.json()['spec']['template_pins'],target_at=None),
                                        headers={'Idempotency-Key':'original-model-target-refresh'})
                                    assert retained_quote.status_code==202,retained_quote.text
                                    retained_result=(await local_http.get(retained_quote.json()['status_url'])).json()['result']
                                    assert retained_result['target_at']==research_body['proposal']['target_at']
                                    await refresh_budget(refresh=True)
                                    spare_preview=await local_http.post(spare_path+'/plans/preview',json={
                                        'expected_version':spare_adopt.json()['resource_version'],'spec':spare_adopt.json()['spec'],
                                        'model_policy':spare_adopt.json()['model_policy']},headers={'Idempotency-Key':'original-model-preview'})
                                    assert spare_preview.status_code==200 and spare_preview.json()['decision']['allowed'],spare_preview.text
                                    assert spare_preview.json()['decision']['evidence']['request']['assessment_phase']=='PLAN_REVIEW'
                                    spare_confirm=await local_http.post(spare_path+'/plans/confirm',json={
                                        'expected_version':spare_adopt.json()['resource_version'],'review_id':spare_preview.json()['review_id'],
                                        'review_hash':spare_preview.json()['review_hash']},headers={'Idempotency-Key':'original-model-confirm'})
                                    assert spare_confirm.status_code==200,spare_confirm.text
                                    frozen_spare=(await local_http.get(spare_path)).json()
                                    frozen_policy=frozen_spare['plan_reference_snapshot']['model_policy']
                                    assert frozen_policy['threshold']==model_inputs['threshold'] and frozen_policy['target_at']==research_body['proposal']['target_at']
                                    assert frozen_policy['spec_hash']==content_hash('OptionExecutionSpec',frozen_spare['plan']['spec'])
                                    assert frozen_policy['spec_hash']!=spare_adopt.json()['model_policy']['spec_hash']
                                    # Review evidence cannot be used for preparation.
                                    reviewed_entry=OptionEntryRequest.model_validate(spare_preview.json()['decision']['evidence']['request'])
                                    with pytest.raises(OptionDomainError) as read_only:
                                        await risk_entry.prepare(reviewed_entry)
                                    assert read_only.value.code=='PLAN_REVIEW_READ_ONLY'
                                    spare_start=await local_http.post(spare_path+'/start',json=frozen_spare['start_request'],
                                        headers={'Idempotency-Key':'original-model-start'})
                                    assert spare_start.status_code==202,spare_start.text
                                    spare_round=spare_start.json()['round_id']
                                    await refresh_budget(refresh=True)
                                    waiting=await local.advance(spare_round)
                                    assert waiting['state']=='PREPARING' and waiting['resolution']['state']=='WAITING', waiting
                                    assert not waiting['entry_counted'] and waiting['grant']['status']=='CLAIMED'
                                    assert waiting['entry_request']['model_policy']==frozen_policy and not market.native.submitted
                                    recovered_local=type(local)(local.repository,risk=local.risk,orders=local.orders,guard=local.guard,protection=local.protection)
                                    await refresh_budget(refresh=True)
                                    recovered_wait=await recovered_local.advance(spare_round)
                                    assert recovered_wait['entry_request']==waiting['entry_request'] and recovered_wait['resolution']['state']=='WAITING'
                                    spare_cancel=await local_http.post('/options-api/v1/rounds/'+spare_round+'/cancel',json={
                                        'context':target.model_dump(mode='json'),'expected_version':recovered_wait['resource_version'],'reason':'original-model-wait-cancel'},
                                        headers={'Idempotency-Key':'original-model-cancel'})
                                    assert spare_cancel.status_code==202,spare_cancel.text
                                    ended=await recovered_local.advance(spare_round)
                                    assert ended['state']=='CANCELED' and not ended['entry_counted'] and not market.native.submitted
                                    # Durable same-key replay does not re-read source
                                    # bytes or acquire another native snapshot.
                                    source_path.write_text('{}')
                                    assert (await local_http.post(path+'/server-research-proposals',json=server_body,
                                        headers={'Idempotency-Key':'original-server-research'})).json()==server_job.json()
                                    changed=await local_http.post(path+'/server-research-proposals',json=server_body,
                                        headers={'Idempotency-Key':'changed-server-source'})
                                    assert changed.status_code==422 and changed.json()['error']['code']=='MODEL_SOURCE_CHANGED',changed.text
                                local.proposals.model_source=None
                                market.service.model_source=None
                                if model_flow:
                                    # The same original order/close/recovery flow,
                                    # with the selected model instead of CUSTOM; no extra
                                    # contracts, accounts or broker submissions.
                                    retained_source=Path(source_directory)/'references.json'
                                    retained_source.write_bytes(source_body)
                                    market.service.model_source=ModelReferenceSource(retained_source,sha256(source_body).hexdigest())
                                    local.proposals.model_source=LocalModelSource(retained_source,sha256(source_body).hexdigest())
                                # Read a fresh original quote proposal after
                                # independent model reviews; do not extend the
                                # old receipt or its five-second quote validity.
                                fresh_body=proposal_body
                                if model_flow:
                                    fresh_body={**server_body,'profit_cap':{**server_body['profit_cap'],
                                        'round_trip_fee_bound_cash':'7.8'}}
                                    if model_flow_kind == 'T03':
                                        # Reuse the original 603 target and current
                                        # 600 underlying: the at-or-below condition
                                        # is met and its cap permits the same entry.
                                        fresh_body['threshold']={**server_body['threshold'],
                                            'level':server_body['profit_cap']['target_prices'][0],
                                            'direction':'AT_OR_BELOW'}
                                fresh_quote=await local_http.post(path+("/server-research-proposals" if model_flow else "/proposals"),json=fresh_body,
                                    headers={"Idempotency-Key":"original-post-model-quote"})
                                assert fresh_quote.status_code==202,fresh_quote.text
                                proposal=(await local_http.get(fresh_quote.json()["status_url"])).json()["result"]
                                # Adopting a pricing source updates only the
                                # durable draft; Risk still independently reviews.
                                adopt_body = {"expected_version": 4, "proposal_hash": proposal["proposal_hash"], "variant_id": "CUSTOM"}
                                if model_flow:
                                    await refresh_budget(refresh=True)
                                    adopt_body.update(variant_id=model_flow_kind,model_template_pin=model_packages[model_flow_kind].pin())
                                chosen = next(v for v in proposal["variants"] if v["variant_id"] == adopt_body["variant_id"])
                                if model_flow:
                                    # A calculated research variant is not entry
                                    # authority. Adoption below must obtain its
                                    # own successful, fresh Risk review.
                                    assert chosen['calculation_available'] and not chosen['available'], chosen
                                else:
                                    assert chosen['available'], chosen
                                adopted = await local_http.post(path + "/proposals/" + proposal["proposal_id"] + "/adopt",
                                    headers={"Idempotency-Key": "adopt"}, json=adopt_body)
                                assert adopted.status_code == 200, adopted.text
                                assert adopted.json()["price_inputs"] == draft_body["price_inputs"]
                                spec = type(spec).model_validate(adopted.json()["spec"])
                                model_preview={'model_policy':adopted.json()['model_policy']} if model_flow else {}
                                assert spec.order_policy.entry_signed_limit == "1.5"
                                assert not market.native.submitted
                                # Exercise the actual account settings on the same original
                                # entry: zero BP blocks its read-only preview; restore before trading.
                                limits_path='/options-api/v1/accounts/current/limits'
                                limits_read=await local_http.get(limits_path)
                                assert limits_read.status_code==200,limits_read.text
                                original_limits=limits_read.json()
                                assert not original_limits['can_edit'] and original_limits['resource_version']==0
                                limits_body=dict(context=target.model_dump(mode='json'),expected_version=0,
                                    max_open_risk_cash=original_limits['max_open_risk_cash'],bp_limit_cash='0')
                                assert (await local_http.post(limits_path,json=limits_body,headers={'Idempotency-Key':'limits'})).status_code==403
                                limit_headers={'Authorization':'Bearer '+admin,'Idempotency-Key':'limits'}
                                zero_limits=await local_http.post(limits_path,json=limits_body,headers=limit_headers)
                                assert zero_limits.status_code==200 and zero_limits.json()['resource_version']==1,zero_limits.text
                                assert (await local_http.post(limits_path,json=limits_body,headers=limit_headers)).json()==zero_limits.json()
                                stale=await local_http.post(limits_path,json=limits_body,headers={**limit_headers,'Idempotency-Key':'stale-limits'})
                                assert stale.status_code==409,stale.text
                                # The production Account collector must preserve these settings.
                                await refresh_budget(refresh=True)
                                assert (await local_http.get(limits_path)).json()['bp_limit_cash']=='0'
                                blocked_preview=await local_http.post(path+'/plans/preview',headers={'Idempotency-Key':'limits-preview'},
                                    json={'expected_version':5,'spec':spec.model_dump(mode='json'),**model_preview})
                                assert blocked_preview.status_code==200 and not blocked_preview.json()['decision']['allowed'],blocked_preview.text
                                assert 'ACCOUNT_BP_EXCEEDED' in str(blocked_preview.json()),blocked_preview.text
                                restored_limits=await local_http.post(limits_path,json=dict(limits_body,expected_version=1,
                                    bp_limit_cash=original_limits['bp_limit_cash']),headers={**limit_headers,'Idempotency-Key':'restore-limits'})
                                assert restored_limits.status_code==200 and restored_limits.json()['resource_version']==2,restored_limits.text
                                assert not market.native.submitted
                                preview = await local_http.post(path + "/plans/preview", headers={"Idempotency-Key": "preview"},
                                    json={"expected_version": 5, "spec": spec.model_dump(mode="json"),**model_preview})
                                assert preview.status_code == 200 and preview.json()["decision"]["allowed"], preview.text
                                review = preview.json()
                                confirmation = {"expected_version": 5, "review_id": review["review_id"], "review_hash": review["review_hash"]}
                                confirmed = await local_http.post(path + "/plans/confirm", headers={"Idempotency-Key": "confirm"}, json=confirmation)
                                assert confirmed.status_code == 200, confirmed.text
                                assert (await local_http.post(path + "/plans/confirm", headers={"Idempotency-Key": "confirm"}, json=confirmation)).json() == confirmed.json()
                                spec = type(spec).model_validate(confirmed.json()["spec"])
                                inbox_plan_filters = dict(plan_id=confirmed.json()["plan_id"], plan_version=spec.plan_version,
                                    template_id=spec.template_pins[0].template_id if spec.template_pins else 'CUSTOM',
                                    from_date=inbox_page['items'][0]['created_at'][:10], to_date=inbox_page['items'][0]['created_at'][:10])
                                confirmed_inbox = await local_http.get('/options-api/v1/imports', params=inbox_plan_filters)
                                assert confirmed_inbox.status_code == 200 and len(confirmed_inbox.json()['items']) == 1, confirmed_inbox.text
                                wrong_plan_inbox = await local_http.get('/options-api/v1/imports', params={**inbox_plan_filters, 'plan_version':spec.plan_version + 1})
                                assert wrong_plan_inbox.status_code == 200 and not wrong_plan_inbox.json()['items']
                                confirmed_inbox_export = await local_http.get('/options-api/v1/imports/export', params=inbox_plan_filters)
                                assert confirmed_inbox_export.status_code == 200 and confirmed_inbox_export.headers['x-options-row-count'] == '1'
                                assert not market.native.submitted
                                confirmed_details = (await local_http.get(path)).json()
                                references = confirmed_details["plan_reference_snapshot"]
                                assert references["plan_id"] == confirmed.json()["plan_id"]
                                assert references["spec_hash"] == content_hash("OptionExecutionSpec", spec.model_dump(mode="json"))
                                assert [item["entry_reference_price"] for item in references["legs"]] == [
                                    "2.6" if leg.ratio > 0 else "1.1" for leg in spec.legs]
                                assert all(item["selected_source"] == "MANUAL" and item["quote_as_of"] is None for item in references["legs"])
                                assert (await LocalOptionsRepository(sessions).read(spec.basket_id, subject))["plan_reference_snapshot"] == references
                                workspace_query = dict(plan_id=confirmed.json()["plan_id"])
                                empty_workspace = await local_http.get(path + "/workspace", params=workspace_query)
                                assert empty_workspace.status_code == 200, empty_workspace.text
                                assert empty_workspace.json()["source_state"] == "NOT_STARTED"
                                assert empty_workspace.json()["stage"] == "waiting" and empty_workspace.json()["position"] is None
                                assert (await local_http.get(path + "/workspace", params=workspace_query,
                                    headers={"Authorization": "Bearer " + foreign})).status_code == 404
                                chart_query = dict(plan_id=confirmed.json()["plan_id"], time_from="2026-10-06T14:00:00Z",
                                    time_to="2026-10-06T14:01:00Z", limit=1)
                                chart = await local_http.get(path + "/market/history", params=chart_query)
                                assert chart.status_code == 200, chart.text
                                assert chart.json()["bars"][0]["open"] == "1.123456789012"
                                assert chart.json()["price_basis"] == "NATIVE_TRADE_OHLC_RAW"
                                assert chart.json()["underlying"]["bars"][0]["open"] == "600.125"
                                assert chart.json()["underlying"]["context"] == target.model_dump(mode="json")
                                assert chart.json()["underlying"]["source"] == "ALPACA:native_stock_market"
                                assert chart.json()["underlying"]["coverage"] == "PARTIAL"
                                assert chart.json()["coverage"] == "PARTIAL" and chart.json()["next_cursor"]
                                chart_next = await local_http.get(path + "/market/history", params=dict(chart_query, cursor=chart.json()["next_cursor"]))
                                assert chart_next.status_code == 200, chart_next.text
                                assert chart_next.json()["acquisition_complete"] and chart_next.json()["coverage"] == "PARTIAL"
                                chart_stream = await local_http.get(path + "/market/events", params=dict(plan_id=confirmed.json()["plan_id"], follow="false"))
                                assert chart_stream.status_code == 200, chart_stream.text
                                chart_frames = [json.loads(line[6:]) for line in chart_stream.text.splitlines() if line.startswith("data: ")]
                                assert chart_frames[-1]["net_liquidation"] == "1.3", chart_stream.text
                                assert chart_frames[-1]["quality_reasons"] == [] and chart_frames[-1]["display_only"]
                                assert chart_frames[-1]["underlying_quote"]["bid"] == "600.1", chart_stream.text
                                assert chart_frames[-1]["underlying_status"] == "OBSERVED"
                                assert market.stock_streams and all(stream.closed for stream in market.stock_streams)
                                assert market.manager.active_stream_count == 0
                                assert market.sockets[-1].closed and not market.native.submitted
                                start_body = confirmed_details["start_request"]
                                assert start_body == {"expected_version": 6, "plan_hash": content_hash("OptionExecutionSpec", spec.model_dump(mode="json")),
                                    "trade_date": spec.entry_policy.trade_date, "execution_target": target.model_dump(mode="json")}
                                if os.getenv('ATI_OPTIONS_M3_MAIN_FLOW_ONLY') == 'true':
                                    assert cloud_peer is not None, 'M3 main flow requires the actual Cloud HTTP peer'
                                    assert [item['results'][0]['status'] for item in delivered_receipts] == [
                                        'RECEIVED', 'REVIEWED', 'ACCEPTED_AS_DRAFT']
                                    assert not market.native.submitted
                                    print('M3_MAIN_FLOW ' + json.dumps(dict(signed_bundle_received=True,
                                        receipt_stages=['RECEIVED', 'REVIEWED', 'ACCEPTED_AS_DRAFT'],
                                        basket_id=spec.basket_id, plan_id=confirmed.json()['plan_id'],
                                        plan_hash=start_body['plan_hash'], plan_confirmed=True, native_submissions=0)))
                                    return
                                # The original accepted-but-unsent cancellation
                                # now enters through Local's durable user intent.
                                local.new_entry_enabled = False
                                paused_health = await local_http.get("/options-api/v1/operations/health")
                                assert paused_health.status_code == 200 and paused_health.json()["new_entry_enabled"] is False
                                assert (await local_http.get("/health")).json()["new_entry_enabled"] is False
                                for endpoint in ("/start", "/grants/daily-first"):
                                    blocked = await local_http.post(path + endpoint, headers={"Idempotency-Key": "paused-new-entry"}, json=start_body)
                                    assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "OPTIONS_NEW_ENTRY_DISABLED", blocked.text
                                assert (await local_http.get(path)).json()["resource_version"] == start_body["expected_version"]
                                local.new_entry_enabled = True
                                approval = await local_http.post(path + "/grants/daily-first", headers={"Idempotency-Key": "approve-daily"}, json=start_body)
                                assert approval.status_code == 201, approval.text
                                assert (await local_http.post(path + "/grants/daily-first", headers={"Idempotency-Key": "approve-daily"}, json=start_body)).json() == approval.json()
                                daily_grant_id = approval.json()["grant"]["grant_id"]
                                assert (await local_http.get(approval.json()["status_url"])).json()["grant"]["status"] == "AVAILABLE"
                                assert not market.native.submitted
                                local.new_entry_enabled = False
                                assert (await local_http.post(path + "/grants/daily-first", headers={"Idempotency-Key": "approve-daily"}, json=start_body)).json() == approval.json()
                                # Reconstruct before consuming the separate
                                # daily approval. The API itself creates no order.
                                local = LocalOptionsService(LocalOptionsRepository(sessions), risk=entry_client, orders=options, guard=guard,
                                    protection=OptionProtectionClient("http://risk", service_token=tokens["options"], client=risk_http), new_entry_enabled=False)
                                await local.run_once()
                                paused_grant = await local.grants.get(daily_grant_id)
                                assert paused_grant["grant"]["status"] == "AVAILABLE" and paused_grant["round_id"] is None
                                assert paused_grant["reasons"] == ["OPTIONS_NEW_ENTRY_DISABLED"] and not market.native.submitted
                                # The preceding Cloud/plan flow can exceed Account's
                                # five-second admission window. Use its real collector
                                # before resuming entry, as the running service does.
                                await refresh_budget(refresh=True)
                                local.new_entry_enabled = True
                                for _ in range(3):
                                    await local.run_once()
                                    daily_grant = await local.grants.get(daily_grant_id)
                                    if daily_grant['grant']['status'] == 'CONSUMED': break
                                    assert daily_grant['grant']['status'] == 'AVAILABLE' and daily_grant['round_id'] is None
                                    assert not market.native.submitted
                                    await refresh_budget(refresh=True)
                                assert daily_grant["grant"]["status"] == "CONSUMED", {
                                    "status": daily_grant["grant"]["status"], "reasons": daily_grant["reasons"],
                                    "last_decision": daily_grant["last_decision"]}
                                canceled_round = daily_grant["round_id"]
                                canceled_state = await local.repository.round(canceled_round)
                                assert canceled_state["grant"]["mode"] == "DAILY_FIRST_APPROVED"
                                stop_body = {"execution_target": target.model_dump(mode="json"), "trade_date": spec.entry_policy.trade_date,
                                    "expected_version": (await local_http.get(path)).json()["resource_version"], "reason": "stop today's automatic entry"}
                                stopped = await local_http.post(path + "/stop", headers={"Idempotency-Key": "stop-daily"}, json=stop_body)
                                assert stopped.status_code == 200, stopped.text
                                assert (await local_http.post(path + "/stop", headers={"Idempotency-Key": "stop-daily"}, json=stop_body)).json() == stopped.json()
                                assert await local.repository.round(canceled_round) == canceled_state
                                canceled_preparation = OptionEntryPrepared.model_validate(canceled_state["preparation"])
                                unsent = canceled_preparation.protection.entry_authorization.command
                                paused_entry = OptionEntryRequest.model_validate(canceled_state["entry_request"])
                                guardian.new_entry_enabled = False
                                local.new_entry_enabled = False
                                assert (await entry_client.prepare_outcome(paused_entry)).preparation == canceled_preparation
                                assert (await entry_client.evaluate(paused_entry)).reasons == ["OPTIONS_NEW_ENTRY_DISABLED"]
                                with pytest.raises(OptionDomainError, match="OPTIONS_NEW_ENTRY_DISABLED"):
                                    await orders_app.state.option_group_service.dispatch(unsent)
                                with pytest.raises(OptionDomainError, match="OPTIONS_NEW_ENTRY_DISABLED"):
                                    await guardian.entry_authority(unsent)
                                assert (await exposure.get(scope, unsent.order_group.reservation_id))["status"] == "HELD"
                                # These pause/idempotence checks can outlast the
                                # independent five-second Account sample too.
                                await refresh_budget(refresh=True)
                                downgrade = await upgrade_guard.readiness(sessions, account_key=scope.key)
                                assert not downgrade["ready"] and downgrade["counts"]["reservations"] > 0 and downgrade["counts"]["groups"] > 0
                                assert not market.native.submitted
                                cancellation = {"context": target.model_dump(mode="json"),
                                    "expected_version": canceled_state["resource_version"], "reason": "user canceled before sending"}
                                cancel_path = "/options-api/v1/rounds/" + canceled_round + "/cancel"
                                cancel_view = (await local_http.get(cancel_path.removesuffix("/cancel"))).json()
                                assert cancel_view["control_context"]["requests"]["cancel"] == {key: value for key, value in cancellation.items() if key != "reason"}
                                canceled = await local_http.post(cancel_path, headers={"Idempotency-Key": "cancel-unsent"}, json=cancellation)
                                assert canceled.status_code == 202, canceled.text
                                assert (await local_http.post(cancel_path, headers={"Idempotency-Key": "cancel-unsent"}, json=cancellation)).json() == canceled.json()
                                await local.run_once()
                                await guardian.observe_once()
                                await guardian.observe_once()
                                await local.run_once()
                                closed_cancellation = await local.repository.round(canceled_round)
                                assert closed_cancellation["state"] == "CLOSED", closed_cancellation
                                assert not closed_cancellation["entry_counted"]
                                assert not await local.grants.pending()
                                assert (await local.grants.get(daily_grant_id))["grant"]["status"] == "REVOKED"
                                aborted = await groups.details(target, unsent.order_group.order_group_id)
                                assert aborted["order_group"]["status"] == "CANCELED" and aborted["admission_phase"] == "ABORTED"
                                with pytest.raises(OptionDomainError, match="DISPATCH_NOT_PENDING"):
                                    await orders_app.state.option_group_service.dispatch(unsent)
                                assert not market.native.submitted and not market.native.cancellations
                                assert (await exposure.get(scope, unsent.order_group.reservation_id))["status"] == "RELEASED"
                                guardian.new_entry_enabled = True
                                local.new_entry_enabled = True
                                api_local.new_entry_enabled = True
                                await refresh_budget()
                                start_body["expected_version"] = (await local_http.get(path)).json()["resource_version"]
                                start_key = "start"
                                if os.getenv("ATI_OPTIONS_UI_TEST_URL"):
                                    from tests.options_workbench_flow import start_confirmed_plan
                                    started, start_key = await start_confirmed_plan(local_http, spec.basket_id, start_body)
                                    # The optional browser adds elapsed UI time; collect the
                                    # original account budget again before Risk prepares.
                                    await refresh_budget(refresh=True)
                                else:
                                    started = await local_http.post(path + "/start", headers={"Idempotency-Key": start_key}, json=start_body)
                                assert started.status_code == 202, started.text
                                assert (await local_http.post(path + "/start", headers={"Idempotency-Key": start_key}, json=start_body)).json() == started.json()
                                api_local.new_entry_enabled = False
                                assert (await local_http.post(path + "/start", headers={"Idempotency-Key": start_key}, json=start_body)).json() == started.json()
                                api_local.new_entry_enabled = True
                                round_id = started.json()["round_id"]
                                rounds_page = (await local_http.get("/options-api/v1/rounds", params={"basket_id": spec.basket_id, "status": "PREPARING"})).json()
                                assert [item["round_id"] for item in rounds_page["items"]] == [round_id]
                                summary = rounds_page["items"][0]
                                assert summary["plan_id"] == (await local_http.get(path)).json()["plan"]["plan_id"]
                                assert summary["plan_version"] == spec.plan_version and summary["execution_target"] == target.model_dump(mode="json")
                                assert "entry_request" not in summary and "preparation" not in summary
                                calendar_response = await local_http.get("/options-api/v1/calendar", params={"basket_id": spec.basket_id, "limit": 1})
                                assert calendar_response.status_code == 200, calendar_response.text
                                calendar_page = calendar_response.json()
                                assert len(calendar_page["items"]) == 1 and calendar_page["next_cursor"]
                                assert "spec" not in calendar_page["items"][0] and "bindings" not in calendar_page["items"][0]
                                next_action = await local_http.get("/options-api/v1/calendar", params={"basket_id": spec.basket_id, "limit": 1, "cursor": calendar_page["next_cursor"]})
                                assert next_action.status_code == 200, next_action.text
                                assert next_action.json()["items"][0]["event_id"] != calendar_page["items"][0]["event_id"]
                                action_rows = (await local_http.get("/options-api/v1/calendar", params={"basket_id": spec.basket_id})).json()["items"]
                                assert {item["kind"] for item in action_rows} == {"ENTRY_OPEN", "ENTRY_DEADLINE", "EXIT_DUE", "EXPIRY"}
                                assert next(item for item in action_rows if item["kind"] == "EXPIRY")["at"] is None
                                broker_calendar = await local_http.get("/options-api/v1/baskets/" + spec.basket_id + "/calendar", params={"trade_date": spec.legs[0].contract.expiry})
                                assert broker_calendar.status_code == 200, broker_calendar.text
                                assert broker_calendar.json()["evidence"]["query"]["context"] == target.model_dump(mode="json")
                                assert broker_calendar.json()["plan_version"] == spec.plan_version
                                feed = (await local_http.get("/options-api/v1/events", params={"limit": 200})).json()
                                resumed = await local_http.get("/options-api/v1/events", params={"follow": False, "limit": 1},
                                    headers={"Accept": "text/event-stream", "Last-Event-ID": str(feed["next_cursor"] - 1)})
                                assert resumed.status_code == 200 and resumed.headers["content-type"].startswith("text/event-stream")
                                assert [line for line in resumed.text.splitlines() if line.startswith("id:")] == ["id: " + str(feed["next_cursor"])]
                                # Reconstruct the repository/service before the
                                # durable worker consumes the opening request.
                                local = LocalOptionsService(LocalOptionsRepository(sessions), risk=entry_client, orders=options, guard=guard,
                                    protection=OptionProtectionClient("http://risk", service_token=tokens["options"], client=risk_http))
                                local.new_entry_enabled = False
                                await local.run_once()
                                pending_entry = await local.repository.round(round_id)
                                assert pending_entry["state"] == "PREPARING" and pending_entry["preparation"] is None
                                assert pending_entry["reasons"] == ["OPTIONS_NEW_ENTRY_DISABLED"] and not market.native.submitted
                                local.new_entry_enabled = True
                                guardian.new_entry_enabled = False
                                await local.run_once()
                                assert (await local.repository.round(round_id))["state"] == "PREPARING"
                                assert await risk_app.state.option_entry_service.previous(OptionEntryRequest.model_validate(pending_entry["entry_request"])) is None
                                async def work_and_dispatch(session_id, worker=None, *, opening=False):
                                    # Production has independent Local, Guardian and
                                    # Orders workers. Dispatch accepted commands
                                    # while the producer continues its bookkeeping;
                                    # waiting for the whole batch and reading results
                                    # first consumes a real deadline in this fixture.
                                    async def send():
                                        async with asyncio.timeout(30):
                                            while True:
                                                for pending in await orders_app.state.option_group_service.dispatches.pending():
                                                    if (pending.order_group.protection_session_id == session_id
                                                            and (pending.order_group.action == 'OPEN') == opening):
                                                        return pending, await orders_app.state.option_group_service.dispatch(pending)
                                                await asyncio.sleep(.01)
                                    tasks = [asyncio.create_task((worker or guardian.observe_once)()), asyncio.create_task(send())]
                                    try:
                                        return (await asyncio.gather(*tasks))[1]
                                    finally:
                                        for task in tasks:
                                            if not task.done(): task.cancel()
                                        await asyncio.gather(*tasks, return_exceptions=True)
                                guardian.new_entry_enabled = True
                                async def consume_open_request():
                                    for _ in range(3):
                                        await local.run_once()
                                        advanced = await local.repository.round(round_id)
                                        if advanced['state'] != 'PREPARING':
                                            assert advanced['state'] == 'OPEN_ACCEPTED', advanced.get('reasons', advanced)
                                            return
                                        assert advanced.get('resolution', {}).get('state') == 'WAITING'
                                        assert not market.native.submitted
                                        await refresh_budget(refresh=True)
                                    raise AssertionError('Opening did not leave its monitoring state.')
                                # Orders consumes accepted work independently of
                                # Local's following reconciliation/projection reads.
                                dispatched_open, opening = await work_and_dispatch(repository.session_id(target, round_id),
                                    consume_open_request, opening=True)
                                advanced = await local.repository.round(round_id)
                                assert advanced['state'] == 'OPEN_ACCEPTED', advanced.get('reasons', advanced)
                                command = OptionEntryPrepared.model_validate(advanced['preparation']).protection.entry_authorization.command
                                assert dispatched_open == command
                                assert advanced["grant"]["mode"] == "MANUAL_SINGLE_ROUND"
                                assert await local.advance(round_id) == advanced
                                entry_request = OptionEntryRequest.model_validate(advanced["entry_request"])
                                preparation = OptionEntryPrepared.model_validate(advanced["preparation"]).check(entry_request)
                                if os.getenv('ATI_OPTIONS_TEST_PAPER_FEED') == 'INDICATIVE':
                                    pricing = preparation.protection.entry_authorization.risk_evidence.market
                                    assert pricing.executable and pricing.feed == 'INDICATIVE'
                                    assert pricing.query.context.environment == 'PAPER'
                                    assert all(q.feed == 'INDICATIVE' and q.quality == 'RESEARCH_ONLY' for q in pricing.quotes)
                                if model_flow:
                                    assert preparation.protection.entry_authorization.risk_evidence.model is not None
                                    assert entry_request.model_policy.kind==model_flow_kind
                                command = preparation.protection.entry_authorization.command
                                prepared = await repository.get(preparation.protection.session.protection_session_id, target)
                                assert prepared.session.status == "PREPARED" and prepared.account_evidence.complete
                                await options.submit_group(command)
                            receipt = preparation.model_dump(mode="json")
                            identity = preparation.protection.session.protection_session_id
                            command = preparation.protection.entry_authorization.command
                            async def user_control(operation, values, key, expected_status=202):
                                current_round = await local.repository.round(round_id)
                                body = {"context": target.model_dump(mode="json"),
                                    "expected_version": current_round["resource_version"], "reason": "user " + operation, **values}
                                control_app = local_options_app(local, jwt_secret="local-fixture-only", worker_enabled=False)
                                async with options_http_client(control_app, "http://options",
                                        headers={"Authorization": "Bearer " + authorization}) as user_http:
                                    base_path = "/options-api/v1/rounds/" + round_id
                                    if operation == "emergency-close":
                                        writer_context = (await user_http.get(base_path + "/writer")).json()
                                        assert writer_context["takeover_allowed"] is (expected_status == 202)
                                        body = {**writer_context["control_request"], "reason": body["reason"], "confirmed": values["confirmed"]}
                                    else:
                                        response_view = await user_http.get(base_path + "/control-context")
                                        assert response_view.status_code == 200, response_view.text
                                        controls = response_view.json()["control_context"]
                                        if operation == "reprice":
                                            option = next(item for item in controls["reprice_groups"] if item["group_id"] == values["group_id"])
                                            body = {**option["request"], "reason": body["reason"], "new_signed_limit": values["new_signed_limit"]}
                                        else:
                                            body = {**controls["requests"][operation], "reason": body["reason"],
                                                **{name: value for name, value in values.items() if not name.startswith("expected_")}}
                                    url = base_path + "/" + operation
                                    response = await user_http.post(url, headers={"Idempotency-Key": key}, json=body)
                                    assert response.status_code == expected_status, response.text
                                    if expected_status != 202:
                                        return response.json()
                                    assert (await user_http.post(url, headers={"Idempotency-Key": key}, json=body)).json() == response.json()
                                    await local.run_once()
                                    status = await user_http.get(response.json()["status_url"])
                                    assert status.status_code == 200 and status.json()["approved_by"] == subject, status.text
                                    return status.json()
                            assert opening.native["status"] == "ACKNOWLEDGED" and len(market.native.submitted) == 1
                            assert (await exposure.get(scope, receipt["reservation"]["reservation_id"]))["status"] == "COMMITTED"
                            await consume_native_orders()
                            async def observe():
                                current = await guardian.heartbeat(await repository.get(identity, target))
                                return await guardian.observe(current)
                            await record(groups, fills, target, command, leg_index=0, quantity=1)
                            actual[spec.legs[0].leg_id] = spec.legs[0].ratio
                            partial = await observe()
                            assert partial.session.status == "RESIDUAL_EXPOSURE"
                            assert {item.leg_id: item.signed_contracts for item in partial.session.actual_legs} == actual
                            await record(groups, fills, target, command, leg_index=1, quantity=1)
                            actual[spec.legs[1].leg_id] = spec.legs[1].ratio
                            await observe()
                            original_open = command
                            current_open = await groups.details(target, command.order_group.order_group_id)
                            replacement_price='1.5' if model_flow else '1.6'
                            open_control = await user_control("reprice", {"group_id": command.order_group.order_group_id,
                                "expected_group_version": current_open["resource_version"], "new_signed_limit": replacement_price,
                                "quote_snapshot_hash": command.quote_snapshot_hash}, "open-reprice")
                            assert open_control["phase"] == "CANCEL_REQUESTED", open_control
                            cancellation = next(item for item, _ in await orders_app.state.option_group_service.cancels.pending()
                                if item.original.order_group.order_group_id == command.order_group.order_group_id)
                            await orders_app.state.option_group_service.dispatch_cancel(cancellation)
                            original_native = market.native.order_records[opening.native["parent_order_ref"]]
                            original_native.update(status="canceled", updated_at=utc_string(datetime.now(timezone.utc)))
                            for leg in original_native["legs"]: leg["filled_qty"] = "1"
                            await market.orders_runner.reconcile_options(ReconcileOptionsRequest(**dataclass_to_payload(native_scope), since=None, cursor=None))
                            await consume_native_orders()
                            await observe()
                            local = LocalOptionsService(LocalOptionsRepository(sessions), risk=entry_client, orders=options, guard=guard,
                                protection=OptionProtectionClient("http://risk", service_token=tokens["options"], client=risk_http))
                            # Drive this accepted control before the unrelated
                            # round projections in Local.run_once. In production
                            # Orders dispatches concurrently with those reads.
                            dispatched_replacement, opening = await work_and_dispatch(identity,
                                lambda: local.process_control(open_control['control_id']), opening=True)
                            completed_control = await local.controls.get(open_control["control_id"])
                            assert completed_control["phase"] == "SUCCEEDED", completed_control
                            entry_replacement = OptionEntryPrepared.model_validate(completed_control["preparation"])
                            command = entry_replacement.protection.entry_authorization.command
                            assert dispatched_replacement == command
                            await local.run_once()
                            assert (await local.process_control(open_control["control_id"])) == completed_control
                            assert command.order_group.groups == 1 and command.order_group.signed_limit == replacement_price
                            if model_flow:
                                replacement_evidence=entry_replacement.protection.entry_authorization.risk_evidence
                                assert replacement_evidence.request.model_policy==entry_request.model_policy
                                assert replacement_evidence.model.inputs.market==replacement_evidence.market
                                assert replacement_evidence.request.replacement.opening_attempts==2
                            assert command.order_group.round_id == original_open.order_group.round_id
                            assert command.order_group.reservation_id == original_open.order_group.reservation_id
                            # Model entry cannot raise the frozen 1.5 cap; its 307.8
                            # price/fee bound stays below the installed 320 BP
                            # floor. Original quote repricing at 1.6 needs 327.8.
                            assert entry_replacement.reservation.held_bp_cash == ("320" if model_flow else "327.8")
                            assert entry_replacement.reservation.bound_order_group_id == command.order_group.order_group_id
                            await options.submit_group(command)
                            assert opening.native["status"] == "ACKNOWLEDGED" and len(market.native.submitted) == 2
                            for index in (0, 1):
                                await record(groups, fills, target, command, leg_index=index, quantity=1, fill_id=f"open-successor-{index}")
                                actual[spec.legs[index].leg_id] = 2 * spec.legs[index].ratio
                            native_open = market.native.order_records[opening.native["parent_order_ref"]]
                            native_open["status"] = "filled"
                            native_open["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for leg in native_open["legs"]: leg["filled_qty"] = leg["qty"]
                            armed = await observe()
                            assert armed.session.status == "ARMED" and armed.account_evidence.complete
                            held = await guardian.evaluate(armed)
                            assert held.last_evaluation.action == "HOLD" and held.last_evaluation.liquidation_value == "1.3"
                            assert held.last_evaluation.entry_signed_premium == "0"
                            if stage_flow:
                                # Original fake native provider, HTTP services and independent
                                # Account/Orders evidence; no real brokerage submission.
                                from ati_shared_sdk.common.options.models import FeeRevision
                                from ati_shared_sdk.common.options.protection import ProtectionReplacementRequest
                                assert not held.profit_stage_completed and held.active_close_intent_id is None
                                for fill in held.orders_evidence.opening_fills:
                                    await fills.record_fee(target,fee=FeeRevision(fill_id=fill.fill_id,revision=1,
                                        fee_cash='0.65',currency='USD',status='FINAL',effective_at=fill.effective_at),
                                        raw_ref='synthetic-t08-final-fee')
                                staged = await guardian.evaluate(await observe())
                                assert staged.last_evaluation.reason == 'PROFIT_STAGE', staged
                                assert staged.requested_groups == 1 and staged.profit_stage_intent_id == staged.active_close_intent_id
                                async def issue_stage():
                                    await guardian.close(await guardian.evaluate(await observe()))
                                staged_command, staged_dispatch = await work_and_dispatch(identity,issue_stage)
                                assert staged_command.order_group.groups == 1 and staged_command.order_group.signed_limit == '-1.2'
                                await consume_native_orders()
                                for index in (0,1):
                                    await record(groups,fills,target,staged_command,leg_index=index,quantity=1,fill_id=f'stage-{index}')
                                    actual[spec.legs[index].leg_id] = spec.legs[index].ratio
                                native_stage=market.native.order_records[staged_dispatch.native['parent_order_ref']]
                                native_stage.update(status='filled',updated_at=utc_string(datetime.now(timezone.utc)))
                                for leg in native_stage['legs']: leg['filled_qty']=leg['qty']
                                await market.orders_runner.reconcile_options(ReconcileOptionsRequest(**dataclass_to_payload(native_scope),since=None,cursor=None))
                                await consume_native_orders()
                                after_stage=await observe()
                                assert after_stage.session.active_close_group_id==staged_command.order_group.order_group_id
                                # Simulate interruption after Orders frees the native terminal
                                # slot but before Risk persists its completed stage marker.
                                query=after_stage.orders_evidence.query
                                await guardian._orders().reconcile_replacement(ProtectionReplacementRequest(query=query,
                                    order_group_id=staged_command.order_group.order_group_id,purpose='PARTIAL_CLOSE',
                                    guardian_instance_id=guardian.instance_id,guardian_epoch=after_stage.session.guardian_epoch))
                                resumed=await guardian.complete_partial_close(after_stage,staged_command.order_group.order_group_id)
                                assert resumed.session.status=='ARMED' and resumed.profit_stage_completed
                                assert resumed.active_close_intent_id is None and resumed.session.active_close_group_id is None
                                assert [leg.signed_contracts for leg in resumed.session.actual_legs]==[1,-1]
                                assert (await exposure.get(scope,receipt['reservation']['reservation_id']))['status']=='COMMITTED'
                                replay=await guardian.complete_partial_close(resumed,staged_command.order_group.order_group_id)
                                assert replay.profit_stage_completed and replay.completed_partial_close_groups==[staged_command.order_group.order_group_id]
                                again=await guardian.evaluate(await observe())
                                assert again.last_evaluation.action=='HOLD' and again.active_close_intent_id is None
                                # The remaining whole group retains its stop and can close.
                                market.native.long_bid='1.4'
                                stopped=await guardian.evaluate(await observe())
                                assert stopped.close_reason=='STOP' and stopped.requested_groups is None
                                async def issue_remainder():
                                    await guardian.close(await guardian.evaluate(await observe()))
                                remainder, remainder_dispatch=await work_and_dispatch(identity,issue_remainder)
                                assert remainder.order_group.groups==1 and remainder.order_group.order_group_id!=staged_command.order_group.order_group_id
                                for index in (0,1):
                                    await record(groups,fills,target,remainder,leg_index=index,quantity=1,fill_id=f'remainder-{index}')
                                    actual[spec.legs[index].leg_id]=0
                                native_remainder=market.native.order_records[remainder_dispatch.native['parent_order_ref']]
                                native_remainder.update(status='filled',updated_at=utc_string(datetime.now(timezone.utc)))
                                for leg in native_remainder['legs']:leg['filled_qty']=leg['qty']
                                await market.orders_runner.reconcile_options(ReconcileOptionsRequest(**dataclass_to_payload(native_scope),since=None,cursor=None))
                                await consume_native_orders()
                                closed=await guardian.finalize(await observe())
                                assert closed.session.status=='CLOSED'
                                print('T08_STAGE_FLOW '+json.dumps(dict(stage_groups=1,remaining_protected_groups=1,
                                    interrupted_reconciliation_recovered=True,stage_repeated=False,remainder_stop_closed=True,
                                    real_orders=False)))
                                return
                            # The original active round retains Risk's facts when
                            # the Local observation fails; no extra trade is sent.
                            await local.reconcile(round_id)
                            observed_round = await local.repository.round(round_id)
                            assert observed_round['state'] == 'ARMED'
                            protection_client = local.protection
                            class UnavailableProtectionRead:
                                async def get(self, *args, **kwargs):
                                    raise OptionDomainError('PROTECTION_UNAVAILABLE', 'Fixture read unavailable.', status=503)
                            before_observation_submissions = len(market.native.submitted)
                            local.protection = UnavailableProtectionRead()
                            try:
                                await local.run_once(include_exchange=False)
                            finally:
                                local.protection = protection_client
                            unavailable_round = await LocalOptionsRepository(sessions).round(round_id)
                            assert unavailable_round['state'] == 'ARMED' and unavailable_round['protection'] == observed_round['protection']
                            assert unavailable_round['reasons'] == observed_round['reasons']
                            assert unavailable_round['local_observation']['last_error'] == 'PROTECTION_UNAVAILABLE'
                            assert unavailable_round['local_observation']['last_successful_at'] == observed_round['local_observation']['last_successful_at']
                            observation_app = local_options_app(local, jwt_secret='local-fixture-only', worker_enabled=False)
                            async with options_http_client(observation_app, 'http://options',
                                    headers={'Authorization':'Bearer ' + authorization}) as observation_http:
                                observation_health = (await observation_http.get('/options-api/v1/operations/health')).json()
                                observation_item = next(item for item in observation_health['rounds']['items'] if item['round_id'] == round_id)
                                assert observation_item['local_observation']['last_error'] == 'PROTECTION_UNAVAILABLE'
                                assert observation_item['protection']['lease_expires_at'] == held.session.lease_expires_at
                                assert observation_item['protection_observation']['evaluated_at'] == held.last_evaluation.evaluated_at
                                assert observation_item['protection_observation']['capability_revision'] == held.market_evidence.capability_revision
                            await local.reconcile(round_id)
                            restored_round = await local.repository.round(round_id)
                            assert restored_round['state'] == 'ARMED' and restored_round['local_observation']['last_error'] is None
                            assert len(market.native.submitted) == before_observation_submissions
                            from decimal import Decimal
                            async def workspace_facts():
                                app = local_options_app(local, jwt_secret="local-fixture-only", worker_enabled=False)
                                async with options_http_client(app, "http://options",
                                        headers={"Authorization": "Bearer " + authorization}) as workspace_http:
                                    response = await workspace_http.get(path + "/workspace", params=workspace_query)
                                    assert response.status_code == 200, response.text
                                    return response.json()
                            # The outage/read-only checks above deliberately do
                            # not run Guardian. Resume its real observation and
                            # evaluation before asserting a current liquidation
                            # value; old quotes must stay unavailable in the UI.
                            held = await guardian.evaluate(await observe())
                            await local.reconcile(round_id)
                            owned_workspace = await workspace_facts()
                            assert owned_workspace["round_id"] == round_id and owned_workspace["position"]["matched_groups"] == 2
                            assert [item["signed_contracts"] for item in owned_workspace["position"]["positions"]] == [2,-2]
                            assert [item["entry_average"] for item in owned_workspace["position"]["positions"]] == ["1.123456789012"] * 2
                            assert owned_workspace["position"]["unrealized_gross_cash"] == "260", owned_workspace["position"]
                            assert owned_workspace["position"]["realized_gross_cash"] == "0"
                            assert owned_workspace["position"]["round_gross_cash"] == "260"
                            assert owned_workspace["position"]["round_net_cash"] is None and owned_workspace["position"]["missing_fee_count"] == 4
                            assert owned_workspace["protection"]["active"]
                            assert owned_workspace["protection"]["effective_stop_value"] == held.session.effective_stop_value
                            local.new_entry_enabled = False
                            guardian.new_entry_enabled = False
                            tightened_stop = str((Decimal(held.session.effective_stop_value) + Decimal("1.3")) / 2)
                            tightened = await user_control("tighten", {"expected_protection_version": held.session.resource_version,
                                "new_stop_value": tightened_stop}, "tighten")
                            assert tightened["phase"] == "SUCCEEDED", tightened
                            assert Decimal(tightened["result"]["session"]["effective_stop_value"]) == Decimal(tightened_stop)
                            assert Decimal((await workspace_facts())["protection"]["effective_stop_value"]) == Decimal(tightened_stop)
                            held = await repository.get(identity, target)
                            market.native.long_bid = "1.5"
                            # Read-only workspace/control checks do not run the
                            # Guardian input worker. Observe fresh Account/Orders
                            # inputs before the next original protection cycle.
                            held = await guardian.observe(held)
                            triggered = await guardian.evaluate(held)
                            assert triggered.last_evaluation.reason == "STOP" and triggered.close_reason == "STOP", (
                                triggered.last_evaluation.reason, triggered.last_evaluation.quality_reasons)
                            assert triggered.session.status == "EXIT_REQUESTED" and triggered.active_close_intent_id
                            # The original exit remains requested when its
                            # executable price is unavailable; facts are not lost.
                            exit_market = guardian.market
                            before_blocked_submissions = len(market.native.submitted)
                            guardian.market = None
                            try:
                                unavailable_exit = await guardian.evaluate(triggered)
                                assert 'EXIT_BLOCKED_PRICE' in unavailable_exit.health_reasons
                                try:
                                    await guardian.close(unavailable_exit)
                                    assert False, 'An unavailable exit price must not issue a permit.'
                                except OptionDomainError as error:
                                    assert error.code == 'EXIT_BLOCKED_PRICE'
                                    blocked_exit = await repository.input_failure(identity, target, owner=guardian.instance_id,
                                        epoch=unavailable_exit.session.guardian_epoch, reason=error.code)
                            finally:
                                guardian.market = exit_market
                            assert blocked_exit.session.status == 'EXIT_REQUESTED'
                            assert blocked_exit.active_close_intent_id == triggered.active_close_intent_id
                            assert blocked_exit.session.actual_legs == triggered.session.actual_legs
                            assert blocked_exit.close_authorization is None
                            await local.reconcile(round_id)
                            blocked_app = local_options_app(local, jwt_secret='local-fixture-only', worker_enabled=False)
                            async with options_http_client(blocked_app, 'http://options',
                                    headers={'Authorization':'Bearer ' + authorization}) as blocked_http:
                                blocked_health = (await blocked_http.get('/options-api/v1/operations/health')).json()
                                blocked_summary = next(item for item in blocked_health['rounds']['items'] if item['round_id'] == round_id)
                                assert blocked_summary['state'] == 'EXIT_REQUESTED'
                                assert blocked_summary['protection_observation']['exit_requested'] is True
                                assert 'EXIT_BLOCKED_PRICE' in blocked_summary['protection_observation']['health_reasons']
                            # This fixture drives Guardian manually. Renew the
                            # same writer and refresh ownership before returning
                            # to its original authorize/dispatch sequence.
                            await guardian.heartbeat(blocked_exit)
                            triggered = await guardian.evaluate(await observe())
                            assert triggered.session.status == 'EXIT_REQUESTED' and 'EXIT_BLOCKED_PRICE' not in triggered.health_reasons
                            assert len(market.native.submitted) == before_blocked_submissions
                            requested_close = await user_control("close", {"expected_protection_version": triggered.session.resource_version}, "close")
                            assert requested_close["phase"] == "SUCCEEDED", requested_close
                            assert requested_close["result"]["active_close_intent_id"] == triggered.active_close_intent_id
                            # Continue the original Guardian cycle after the UI
                            # control assertions, with fresh executable inputs.
                            accepted = None
                            async def issue_close():
                                nonlocal triggered, accepted
                                for attempt in range(3):
                                    triggered = await guardian.evaluate(await observe())
                                    try:
                                        accepted = await guardian.close(triggered)
                                        return
                                    except OptionDomainError as exc:
                                        if exc.code not in {'ORDERS_EVIDENCE_STALE', 'ACCOUNT_SNAPSHOT_STALE',
                                                'QUOTE_EXPIRED', 'CLOSE_PERMIT_EXPIRED'} or attempt == 2:
                                            raise
                                        await repository.input_failure(identity, target, owner=guardian.instance_id,
                                            epoch=triggered.session.guardian_epoch, reason=exc.code)
                            dispatched_close, dispatched = await work_and_dispatch(identity, issue_close)
                            authorized = await repository.get(identity, target)
                            close_command = authorized.close_authorization.command
                            assert accepted.resource_id == close_command.order_group.order_group_id
                            assert close_command.order_group.signed_limit == "-0.2"
                            assert dispatched_close == close_command
                            assert close_command.order_group.intent_id == requested_close['result']['active_close_intent_id']
                            assert dispatched.native["status"] == "ACKNOWLEDGED" and len(market.native.submitted) == 3
                            assert await guardian.close(authorized) == accepted
                            assert len(market.native.raw_events) == 5
                            raw_ack = market.native.raw_events[-1]
                            decoded = await market.native.decode_option_event(raw_ack, market.native.resolve)
                            assert raw_ack.source == "ALPACA_ORDER_DETAIL" and decoded.status == "ACKNOWLEDGED"
                            assert decoded.order_id == dispatched.native["parent_order_ref"] and len(decoded.legs) == 2 and decoded.executions == ()
                            assert (await groups.details(target, accepted.resource_id))["order_group"]["status"] == "ACKNOWLEDGED"
                            reconcile_query = ReconcileOptionsRequest(**dataclass_to_payload(native_scope), since=None, cursor=None)
                            reconciled = await market.orders_runner.reconcile_options(reconcile_query)
                            assert reconciled.orders_complete and reconciled.positions_complete and len(reconciled.orders) == 3
                            closing_state = next(item for item in reconciled.orders if item.command_id == close_command.order_group.command_id)
                            assert closing_state.status == "ACKNOWLEDGED" and len(reconciled.positions) == 2
                            assert not reconciled.complete and not reconciled.executions and not reconciled.activities
                            await consume_native_orders()
                            working = await observe()
                            assert working.session.status == "EXIT_WORKING", working.health_reasons
                            assert working.session.active_close_group_id == close_command.order_group.order_group_id
                            group_id = close_command.order_group.order_group_id
                            current = await groups.details(target, group_id)
                            close_control = await user_control("reprice", {"group_id": group_id,
                                "expected_group_version": current["resource_version"], "new_signed_limit": "-0.25",
                                "quote_snapshot_hash": close_command.quote_snapshot_hash}, "close-reprice")
                            assert close_control["phase"] == "SUCCEEDED", close_control
                            reprice_request = OptionReplaceRequest.model_validate(close_control["backend"]["request"])
                            cancel_command = next(command for command, _ in await orders_app.state.option_group_service.cancels.pending()
                                if command.original.order_group.order_group_id == group_id)
                            cancel_receipt = await orders_app.state.option_group_service.dispatch_cancel(cancel_command)
                            assert cancel_receipt.native["status"] == "REQUESTED"
                            assert await orders_app.state.option_group_service.dispatch_cancel(cancel_command, recover=True) == cancel_receipt
                            assert market.native.cancellations == [original_native["id"], dispatched.native["parent_order_ref"]]
                            assert (await groups.details(target, group_id))["order_group"]["status"] == "CANCEL_PENDING"
                            assert (await exposure.get(scope, receipt["reservation"]["reservation_id"]))["status"] == "COMMITTED"
                            # One group fills before cancellation. Reconcile the
                            # original terminal facts, then replace only the rest.
                            for index in (0, 1):
                                await record(groups, fills, target, close_command, leg_index=index, quantity=1)
                                actual[spec.legs[index].leg_id] //= 2
                            native_order = market.native.order_records[dispatched.native["parent_order_ref"]]
                            native_order["status"] = "canceled"
                            native_order["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for leg in native_order["legs"]: leg["filled_qty"] = "1"
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            original_native_close = native_order
                            partially_closed = await observe()
                            replaced = await guardian.replace_close(partially_closed)
                            authorized = await repository.get(identity, target)
                            replacement = authorized.close_authorization
                            assert replacement.replaces_group_id == group_id
                            assert replacement.reconciliation_hash == authorized.replacement_receipt.receipt_hash
                            assert replacement.command.order_group.groups == 1
                            assert replacement.command.order_group.signed_limit == "-0.25"
                            assert authorized.replacement_receipt.reprice_request == reprice_request
                            assert replacement.command.order_group.intent_id == close_command.order_group.intent_id
                            assert replacement.command.order_group.order_group_id != group_id
                            original_close = close_command
                            close_command = replacement.command
                            assert replaced.resource_id == close_command.order_group.order_group_id
                            async with sessions() as session:
                                slots = (await session.execute("SELECT group_id FROM option_order_group WHERE active_close_key=:id",
                                    {"id": identity})).mappings().all()
                                assert [item["group_id"] for item in slots] == [replaced.resource_id]
                                instruction = (await session.execute("SELECT phase,successor_group_id FROM option_reprice_request WHERE account_key=:key AND command_id=:id",
                                    {"key": scope.key, "id": reprice_request.command_id})).mappings().first()
                                assert instruction["phase"] == "REPLACED" and instruction["successor_group_id"] == replaced.resource_id
                            assert (await groups.details(target, group_id))["order_group"]["status"] == "CANCELED"
                            dispatched = await orders_app.state.option_group_service.dispatch(close_command)
                            assert dispatched.native["status"] == "ACKNOWLEDGED" and len(market.native.submitted) == 4
                            for index in (0, 1):
                                await record(groups, fills, target, close_command, leg_index=index, quantity=1, fill_id=f"replacement-{index}")
                                actual[spec.legs[index].leg_id] = 0
                            native_order = market.native.order_records[dispatched.native["parent_order_ref"]]
                            native_order["status"] = "filled"
                            native_order["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for leg in native_order["legs"]: leg["filled_qty"] = leg["qty"]
                            reconciled = await market.orders_runner.reconcile_options(reconcile_query)
                            final_order = next(item for item in reconciled.orders if item.command_id == close_command.order_group.command_id)
                            assert final_order.status == "FILLED" and final_order.remaining_groups == 0
                            assert reconciled.positions == () and not reconciled.executions
                            await consume_native_orders()
                            guardian.repository = OptionProtectionRepository(exposure)
                            fee_date = datetime.now(timezone.utc).date().isoformat()
                            fee_id = fee_date.replace("-", "") + "::" + str(uuid4())
                            market.native.fee_records = [dict(id=fee_id, activity_type="FEE", activity_sub_type="ORF",
                                date=fee_date, net_amount="-0.123456789012", description="Option regulatory fee")]
                            flat = await guardian.observe(await guardian.repository.get(identity, target))
                            assert flat.session.status == "FLAT_PENDING_RECONCILE"
                            assert flat.session.active_close_group_id == close_command.order_group.order_group_id
                            assert all(item.signed_contracts == 0 for item in flat.session.actual_legs)
                            assert flat.orders_evidence.financial_sequence > armed.orders_evidence.financial_sequence
                            assert (await exposure.get(scope, receipt["reservation"]["reservation_id"]))["status"] == "COMMITTED"
                            fees = await account.fees(target)
                            assert len(fees.fees) == 1 and not fees.source_complete and not fees.has_more
                            entry = fees.fees[0]
                            assert entry.allocation_status == "UNALLOCATED" and entry.fee.fee_cash == "0.123456789012"
                            assert entry.fee.activity_id == fee_id and entry.fee.effective_date == fee_date
                            assert entry.fee.effective_at is None and entry.fee.broker_execution_id is None
                            assert fees.quality_reasons == ["FEE_SOURCE_RECONCILIATION_REQUIRED"]
                            flat = await guardian.heartbeat(flat)
                            closed = await guardian.finalize(flat)
                            assert closed.session.status == "CLOSED" and closed.session.active_close_group_id is None
                            await local.run_once()
                            assert (await local.repository.round(round_id))["state"] == "CLOSED"
                            downgrade = await upgrade_guard.readiness(sessions, account_key=scope.key)
                            assert downgrade["ready"], downgrade
                            local.new_entry_enabled = True
                            guardian.new_entry_enabled = True
                            flat_workspace = await workspace_facts()
                            assert flat_workspace["round_state"] == "CLOSED" and not flat_workspace["protection"]["active"]
                            assert flat_workspace["protection"]["effective_stop_value"] is None
                            assert all(item["signed_contracts"] == 0 for item in flat_workspace["position"]["positions"])
                            assert flat_workspace["position"]["liquidation_cash"] == "0"
                            assert flat_workspace["stage"] == "archive"
                            assert flat_workspace["archive"]["checked_at"] == closed.terminal_receipt.checked_at
                            assert flat_workspace["archive"]["plan_version"] == spec.plan_version
                            from src.options_service.workspace_views import load_workspace, workspace_view
                            next_spec = copy(spec, plan_version=spec.plan_version + 1)
                            next_source = await load_workspace(local, spec.basket_id, subject, confirmed.json()["plan_id"], next_spec)
                            next_view = workspace_view(next_source, (), now=datetime.now(timezone.utc), feed="provider_native")
                            assert next_view["stage"] == "waiting" and next_view["position"] is None
                            assert next_view["previous_round"]["round_id"] == round_id
                            assert next_view["previous_round"]["plan_version"] == spec.plan_version
                            execution_app = local_options_app(local, jwt_secret="local-fixture-only", worker_enabled=False)
                            async with options_http_client(execution_app, "http://options",
                                    headers={"Authorization": "Bearer " + authorization}) as execution_http:
                                execution_path = "/options-api/v1/rounds/" + round_id + "/execution"
                                first = await execution_http.get(execution_path, params={"kind": "groups", "limit": 1})
                                assert first.status_code == 200, first.text
                                page = first.json()
                                assert len(page["items"]) == 1 and page["next_cursor"] and page["source_state"] == "ORDERS"
                                assert "ownership" not in page and "entry_request" not in page
                                second = await execution_http.get(execution_path, params={"kind": "groups", "limit": 1, "cursor": page["next_cursor"]})
                                assert second.status_code == 200, second.text
                                assert second.json()["items"][0]["group_id"] != page["items"][0]["group_id"]
                                executions = await execution_http.get(execution_path, params={"kind": "fills"})
                                assert executions.status_code == 200, executions.text
                                assert executions.json()["items"] and all(isinstance(fill["price"], str) for fill in executions.json()["items"])
                                inventory = (await execution_http.get(execution_path, params={"kind": "lots"})).json()
                                assert all(lot["signed_remaining_contracts"] == 0 for lot in inventory["items"])
                                all_groups = (await execution_http.get(execution_path)).json()
                                identity_path = execution_path + '/groups/' + close_command.order_group.order_group_id + '/identity'
                                native_identity = await execution_http.get(identity_path)
                                assert native_identity.status_code == 200, native_identity.text
                                native_links = native_identity.json()['links']
                                assert native_links and all(link['broker_order_id'] and link['receipt_id'] for link in native_links)
                                assert {link['broker_order_ref'] for link in native_links} <= set(flat.orders_evidence.ownership.owned_order_refs)
                                assert 'broker_order_session_key' not in native_identity.text
                                assert (await execution_http.get(identity_path,headers={'Authorization':'Bearer '+foreign})).status_code == 404
                                assert (await execution_http.get(execution_path+'/groups/unknown/identity')).status_code == 404
                                execution_filters = dict(basket_id=spec.basket_id, underlying=spec.legs[0].contract.underlying,
                                    broker=target.broker, environment=target.environment, account_id=target.account_id,
                                    plan_id=all_groups['plan_id'], plan_version=spec.plan_version,
                                    template_id=spec.template_pins[0].template_id if spec.template_pins else 'CUSTOM')
                                if spec.template_pins:
                                    execution_filters['template_version'] = spec.template_pins[0].version
                                assert all_groups['plan_version'] == spec.plan_version
                                assert next_spec.plan_version != all_groups['plan_version']
                                for group in all_groups['items']:
                                    for leg in group['legs']:
                                        filled = sum(fill['contracts'] for fill in executions.json()['items'] if not fill['is_bust'] and
                                            (fill['order_group_id'],fill['leg_id']) == (group['group_id'],leg['leg_id']))
                                        assert leg['filled_contracts'] == filled
                                        assert leg['planned_contracts'] == group['groups']*leg['ratio_qty']
                                        assert leg['remaining_contracts'] == leg['planned_contracts']-filled
                                for kind, original in (('groups',all_groups),('fills',executions.json()),('lots',inventory)):
                                    filters = {**execution_filters,'kind':kind}
                                    if kind == 'fills':
                                        filters.update(from_date=min(fill['effective_at'][:10] for fill in original['items']),
                                            to_date=max(fill['effective_at'][:10] for fill in original['items']))
                                    else:
                                        filters.update(from_date=spec.entry_policy.trade_date,to_date=spec.entry_policy.trade_date)
                                    scoped_execution = await execution_http.get(execution_path,params=filters)
                                    assert scoped_execution.status_code == 200,scoped_execution.text
                                    assert scoped_execution.json()['items'] == original['items']
                                    csv_execution = await execution_http.get(execution_path+'/export',params=filters)
                                    assert csv_execution.status_code == 200,csv_execution.text
                                    rows = list(csv.DictReader(io.StringIO(csv_execution.text.lstrip('\ufeff'))))
                                    assert len(rows) == len(original['items']) == int(csv_execution.headers['x-options-row-count'])
                                    assert all(item['plan_version'] == str(spec.plan_version) and item['report_as_of'] == csv_execution.headers['x-options-as-of'] for item in rows)
                                    assert all(json.loads(item['report_filters']) == filters for item in rows)
                                    if kind == 'fills':
                                        assert [item['price'] for item in rows] == [item['price'] for item in original['items']]
                                    assert (await execution_http.get(execution_path+'/export',params=filters,
                                        headers={'Authorization':'Bearer '+foreign})).status_code == 404
                                rejected_cursor = await execution_http.get(execution_path,params={'kind':'groups','status':'FILLED','cursor':page['next_cursor']})
                                assert rejected_cursor.status_code == 422 and 'EXECUTION_CURSOR_INVALID' in rejected_cursor.text
                                wrong_plan = await execution_http.get(execution_path,params={**execution_filters,'plan_version':next_spec.plan_version})
                                assert wrong_plan.status_code == 200 and wrong_plan.json()['items'] == []
                                round_path = '/options-api/v1/rounds/' + round_id
                                gaps = await execution_http.get(round_path + '/reconciliation', params={'limit':1})
                                assert gaps.status_code == 200, gaps.text
                                assert gaps.json()['evidence_sources']['orders']['financial_sequence'] > 0
                                assert gaps.json()['evidence_sources']['guardian']['state'] == 'CLOSED'
                                assert 'observation' not in gaps.json() and 'ownership' not in gaps.json()
                                if gaps.json()['next_cursor']:
                                    next_gaps = await execution_http.get(round_path + '/reconciliation', params={'limit':1,'cursor':gaps.json()['next_cursor']})
                                    assert next_gaps.status_code == 200, next_gaps.text
                                lifecycle = await execution_http.get(round_path + '/lifecycle')
                                assert lifecycle.status_code == 200, lifecycle.text
                                assert lifecycle.json()['items'] == [] and lifecycle.json()['next_cursor'] is None
                                deliveries=await execution_http.get(round_path+'/delivery-lots')
                                assert deliveries.status_code==200,deliveries.text
                                assert deliveries.json()['items']==[] and deliveries.json()['next_cursor'] is None
                                assert deliveries.json()['source_state']=='LIFECYCLE_ALLOCATION'
                                evidence_filters={**execution_filters,'from_date':spec.entry_policy.trade_date,'to_date':spec.entry_policy.trade_date}
                                for view,page in (('reconciliation',gaps.json()),('lifecycle',lifecycle.json()),('delivery-lots',deliveries.json())):
                                    response=await execution_http.get(round_path+'/'+view+'/export',params=evidence_filters)
                                    assert response.status_code==200,response.text
                                    exported=list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))
                                    assert all(item['report_as_of']==response.headers['x-options-as-of'] and item['plan_version']==str(spec.plan_version) for item in exported)
                                    assert len(exported)==int(response.headers['x-options-row-count'])
                                    assert (await execution_http.get(round_path+'/'+view+'/export',params=evidence_filters,
                                        headers={'Authorization':'Bearer '+foreign})).status_code==404
                                    mismatch=await execution_http.get(round_path+'/'+view,params={**evidence_filters,'plan_version':next_spec.plan_version})
                                    assert mismatch.status_code==200 and mismatch.json()['items']==[]
                                if gaps.json()['items']:
                                    kind=gaps.json()['items'][0]['kind']
                                    selected=await execution_http.get(round_path+'/reconciliation',params={**evidence_filters,'status':kind})
                                    assert selected.status_code==200,selected.text
                                    assert all(item['kind']==kind for item in selected.json()['items'])
                                assert (await execution_http.get(round_path + '/lifecycle/1')).status_code == 404
                                # Local reports remain available without research consent.
                                projected = await local.performance.refresh(round_id, subject)
                                assert projected['realized'] and projected['round_id'] == round_id
                                report_path = '/options-api/v1/performance'
                                report = await execution_http.get(report_path, params={'view':'rounds'})
                                assert report.status_code == 200, report.text
                                assert report.json()['summary']['closed_rounds'] == 1
                                assert report.json()['items'][0]['entry_cashflow'] == projected['entry_cashflow']
                                assert report.json()['summary']['net_pnl'] == projected['net_pnl']
                                daily_report = await execution_http.get(report_path, params={'view':'days'})
                                assert daily_report.status_code == 200, daily_report.text
                                day = daily_report.json()['items'][0]
                                assert day['closed_ny_date'] == projected['closed_ny_date'] and day['closed_rounds'] == 1
                                assert day['net_pnl'] == projected['net_pnl']
                                daily_export = await execution_http.get(report_path + '/export', params={'view':'days'})
                                assert daily_export.status_code == 200 and 'closed_ny_date,closed_rounds' in daily_export.text
                                template_id = projected['template_pins'][0]['template_id'] if projected['template_pins'] else 'CUSTOM'
                                template_report = await execution_http.get(report_path, params={'template_id':template_id})
                                assert template_report.status_code == 200, template_report.text
                                assert template_report.json()['summary']['closed_rounds'] == 1
                                installed = await execution_http.get('/options-api/v1/templates/installed')
                                assert installed.status_code == 200, installed.text
                                rule = installed.json()['items'][0]
                                definition_path = '/options-api/v1/templates/installed/T01/1'
                                rule_definition = await execution_http.get(definition_path)
                                assert rule_definition.status_code == 200, rule_definition.text
                                assert digest(rule_definition.json()['definition']) == rule['content_hash']
                                assert rule_definition.json()['changes_confirmed_plans'] is False
                                assert (await execution_http.get('/options-api/v1/templates/installed/T03/1')).status_code == 404
                                csv_report = await execution_http.get(report_path + '/export')
                                assert csv_report.status_code == 200 and round_id in csv_report.text
                                report_rows = list(csv.DictReader(io.StringIO(csv_report.text.lstrip('\ufeff'))))
                                assert {'report_as_of','environment','report_coverage','pending_closed_rounds','round_id'} <= report_rows[0].keys()
                                assert any(item['round_id'] == round_id and item['environment'] == 'PAPER' for item in report_rows)
                                live_report = await execution_http.get(report_path, params={'environment':'LIVE'})
                                assert live_report.json()['items'] == [] and live_report.json()['summary']['closed_rounds'] == 0
                                health_response = await execution_http.get("/options-api/v1/operations/health")
                                assert health_response.status_code == 200, health_response.text
                                health = health_response.json()
                                assert health["database_status"] == "READABLE" and health["workers"]["trading"]["state"] == "DISABLED"
                                assert any(item["round_id"] == round_id for item in health["rounds"]["items"])
                                assert all(item["connection_status"] == "NOT_PROBED" for item in health["dependencies"])
                                diagnostic_path = '/options-api/v1/operations/diagnostics'
                                submitted_before = len(market.native.submitted)
                                diagnostic_response = await execution_http.get(diagnostic_path,params={'round_id':round_id})
                                assert diagnostic_response.status_code == 200, diagnostic_response.text
                                diagnostic = diagnostic_response.json()
                                assert diagnostic['schema'] == 'option.local-diagnostics/v1' and diagnostic['scope'] == 'ROUND'
                                assert diagnostic['selected_round']['state'] == 'CLOSED'
                                assert diagnostic['selected_round']['round_ref'] != round_id
                                assert len(diagnostic['selected_round']['risk_evidence_hash']) == 64
                                assert diagnostic['audit'] and len(diagnostic['audit'][0]['input_hash']) == 64
                                assert diagnostic['content_hash'] == digest({key:value for key,value in diagnostic.items() if key != 'content_hash'})
                                assert target.account_id not in diagnostic_response.text and subject not in diagnostic_response.text
                                assert not any(key in diagnostic_response.text for key in ('"account_id"','"execution_target"','"payload"','"entry_request"'))
                                assert diagnostic_response.headers['cache-control'] == 'no-store'
                                assert 'attachment' in diagnostic_response.headers['content-disposition']
                                assert len(market.native.submitted) == submitted_before
                                audit_response = await execution_http.get("/options-api/v1/audit", params={"limit": 1})
                                assert audit_response.status_code == 200, audit_response.text
                                audit = audit_response.json()
                                assert len(audit["items"]) == 1 and audit["next_cursor"]
                                assert "payload" not in audit["items"][0] and "causation_command_id" not in audit["items"][0]
                                next_audit = (await execution_http.get("/options-api/v1/audit", params={"limit": 1, "cursor": audit["next_cursor"]})).json()
                                assert next_audit["items"][0]["sequence"] < audit["items"][0]["sequence"]
                                audit_path = "/options-api/v1/audit/" + str(audit["items"][0]["sequence"])
                                audit_details = await execution_http.get(audit_path)
                                assert audit_details.status_code == 200, audit_details.text
                                assert audit_details.json()["event"]["event_id"] == audit["items"][0]["event_id"]
                                timeline = await execution_http.get("/options-api/v1/audit", params={"basket_id":spec.basket_id,"limit":100})
                                assert timeline.status_code == 200, timeline.text
                                assert any(item["event_type"] == "command.confirm" for item in timeline.json()["items"])
                                assert any(item["aggregate_type"] == "ExecutionRound" and item["aggregate_id"] == round_id for item in timeline.json()["items"])
                                assert not any(item["aggregate_id"] == spare_id for item in timeline.json()["items"])
                                # Same original trade, queried/exported through each workbench view.
                                scoped_filters = dict(basket_id=spec.basket_id, broker=target.broker, environment=target.environment,
                                    account_id=target.account_id, underlying=spec.legs[0].contract.underlying,
                                    plan_version=projected['plan_version'], template_id=template_id)
                                if projected['template_pins']:
                                    scoped_filters['template_version'] = projected['template_pins'][0]['version']
                                for view in ('baskets','rounds','calendar','audit','operations/health'):
                                    endpoint = '/options-api/v1/' + view
                                    response = await execution_http.get(endpoint,params=scoped_filters)
                                    assert response.status_code == 200, response.text
                                    result = response.json()
                                    listed = result['rounds'] if view == 'operations/health' else result
                                    if view == 'operations/health':
                                        assert result['summary_scope'] == 'ALL_OWNED_ROUNDS_AND_CURRENT_PROCESS'
                                        assert result['round_filters'] == scoped_filters
                                    assert listed['items'], (view, listed)
                                    export_endpoint = '/options-api/v1/rounds' if view == 'operations/health' else endpoint
                                    exported = await execution_http.get(export_endpoint+'/export',params={**scoped_filters,'limit':1})
                                    assert exported.status_code == 200, exported.text
                                    exported_rows = list(csv.DictReader(io.StringIO(exported.text.lstrip('\ufeff'))))
                                    assert len(exported_rows) == len(listed['items'])
                                    assert all(item['basket_id'] == spec.basket_id and item['account_id'] == target.account_id for item in exported_rows)
                                    assert all(item['projection_revision'] == str(listed['projection_revision']) for item in exported_rows)
                                    assert exported.headers['x-options-row-count'] == str(len(exported_rows))
                                    assert exported.headers['x-options-as-of'] and exported.headers['cache-control'] == 'no-store'
                                    wrong_template = (await execution_http.get(endpoint,params={**scoped_filters,'template_version':999})).json()
                                    wrong_environment = (await execution_http.get(endpoint,params={**scoped_filters,'environment':'LIVE'})).json()
                                    if view == 'operations/health':
                                        assert 'local_observation' in exported_rows[0] and 'protection_observation' in exported_rows[0]
                                        assert exported_rows[0]['resource_version'] == str(listed['items'][0]['resource_version'])
                                        assert wrong_template['round_states'] == result['round_states']
                                        wrong_template, wrong_environment = wrong_template['rounds'], wrong_environment['rounds']
                                    assert wrong_template['items'] == [] and wrong_environment['items'] == []
                                all_baskets = await execution_http.get('/options-api/v1/baskets/export',params={'limit':1})
                                assert len(list(csv.DictReader(io.StringIO(all_baskets.text.lstrip('\ufeff'))))) == 2
                                all_audit = await execution_http.get('/options-api/v1/audit/export')
                                assert all_audit.status_code == 200, all_audit.text
                                assert any(item['event_type'] == 'import.command.receive' for item in csv.DictReader(io.StringIO(all_audit.text.lstrip('\ufeff'))))
                                assert (await execution_http.get('/options-api/v1/baskets/export',params={'cursor':first_page['next_cursor']})).status_code == 422
                                assert (await execution_http.get('/options-api/v1/rounds',params={'template_version':1})).status_code == 422
                                assert (await execution_http.get('/options-api/v1/calendar',params={'from_date':'2026-10-09','to_date':'2026-10-08'})).status_code == 422
                                expired_only = await execution_http.get('/options-api/v1/calendar/export',params={'basket_id':spec.basket_id,'kind':'EXPIRY'})
                                expiry_rows = list(csv.DictReader(io.StringIO(expired_only.text.lstrip('\ufeff'))))
                                assert len(expiry_rows) == 1 and expiry_rows[0]['at'] == '' and expiry_rows[0]['expiry_date']
                                dated_audit = await execution_http.get('/options-api/v1/audit',params={'basket_id':spec.basket_id,'from_date':timeline.json()['items'][0]['event_time'][:10],
                                    'to_date':timeline.json()['items'][0]['event_time'][:10],'event_type':'round.state','status':'CLOSED'})
                                assert dated_audit.status_code == 200 and dated_audit.json()['items']
                                outsider = create_access_token("execution-outsider-" + str(uuid4()), secret="local-fixture-only", expire_minutes=5)
                                outsider_rules = await execution_http.get('/options-api/v1/templates/installed',headers={'Authorization':'Bearer '+outsider})
                                assert outsider_rules.json()['items'][0]['references'] == dict(confirmed_versions=0,current_baskets=0)
                                for view in ('baskets','rounds','calendar','audit'):
                                    empty_export = await execution_http.get('/options-api/v1/'+view+'/export',headers={'Authorization':'Bearer '+outsider})
                                    assert empty_export.status_code == 200 and empty_export.headers['x-options-row-count'] == '0'
                                assert (await execution_http.get(diagnostic_path,params={'round_id':round_id},headers={'Authorization':'Bearer '+outsider})).status_code == 404
                                assert (await execution_http.get(execution_path, headers={"Authorization": "Bearer " + outsider})).status_code == 404
                                assert (await execution_http.get(audit_path, headers={"Authorization": "Bearer " + outsider})).status_code == 404
                                assert (await execution_http.get("/options-api/v1/audit", params={"basket_id":spec.basket_id}, headers={"Authorization":"Bearer "+outsider})).status_code == 404
                                for suffix in ('/reconciliation','/lifecycle','/lifecycle/1','/delivery-lots'):
                                    assert (await execution_http.get(round_path + suffix,headers={'Authorization':'Bearer ' + outsider})).status_code == 404
                                outsider_health = (await execution_http.get("/options-api/v1/operations/health", headers={"Authorization": "Bearer " + outsider})).json()
                                assert outsider_health["round_states"] == {} and outsider_health["rounds"]["items"] == []
                                outsider_report = await execution_http.get(report_path, headers={'Authorization':'Bearer ' + outsider})
                                assert outsider_report.json()['items'] == [] and outsider_report.json()['summary']['closed_rounds'] == 0
                            assert (await local.repository.read(spec.basket_id, subject))["status"] == "READY"
                            assert closed.terminal_receipt is not None and not closed.health_reasons
                            assert len(closed.terminal_receipt.terminal_groups) == 4
                            released = await exposure.get(scope, receipt["reservation"]["reservation_id"])
                            assert released["status"] == "RELEASED" and released["remaining_bp_cash"] == "0"
                            assert released["release_evidence_ref"] == closed.terminal_receipt.receipt_hash
                            assert await guardian.finalize(closed) == closed
                            async with sessions() as session:
                                terminal = (await session.execute("SELECT payload FROM option_terminal_reconciliation WHERE receipt_hash=:hash",
                                    {"hash": closed.terminal_receipt.receipt_hash})).mappings().first()
                                assert terminal is not None
                                slots = (await session.execute("SELECT COUNT(*) AS n FROM option_order_group WHERE active_close_key=:id",
                                    {"id": identity})).mappings().first()
                                assert slots["n"] == 0
                                raw = (await session.execute("""SELECT raw_payload FROM broker_option_lifecycle_evidence
                                    WHERE account_key=:key AND raw_hash=:hash""",
                                    {"key": scope.key, "hash": entry.fee.raw_ref})).mappings().first()
                                assert raw is not None and fee_id.encode() in bytes(raw["raw_payload"])
                            # The original canceled opening reports its last matched
                            # group after this round was closed and released.
                            for index in (0, 1):
                                await record(groups, fills, target, original_open, leg_index=index, quantity=1,
                                    fill_id=f"late-open-{index}")
                                actual[spec.legs[index].leg_id] = spec.legs[index].ratio
                            original_native["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for leg in original_native["legs"]: leg["filled_qty"] = "2"
                            # The canceled close's first fill is also corrected
                            # by the broker. Preserve its release baseline and
                            # reconcile the new actual quantity before recovery.
                            for index in (0, 1):
                                await record(groups, fills, target, original_close, leg_index=index, quantity=1, revision=2, bust=True)
                                actual[spec.legs[index].leg_id] += spec.legs[index].ratio
                            original_native_close["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for leg in original_native_close["legs"]: leg["filled_qty"] = "0"
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            notices = await orders.recoveries(target)
                            assert len(notices.items) == 1 and notices.items[0].phase == "PENDING"
                            await guardian.recover_once()
                            recovered = await repository.get(identity, target)
                            assert recovered.session.status == "RECOVERING" and recovered.recovery.phase == "ACTIVE"
                            recovered_workspace = await workspace_facts()
                            assert recovered_workspace["stage"] == "position" and recovered_workspace["archive"] is None
                            assert ALLOCATION_CHANGED in recovered.orders_evidence.ownership.quality_reasons
                            restored = await exposure.get(scope, recovered.reservation_id)
                            assert restored["status"] == "COMMITTED" and restored["remaining_bp_cash"] == restored["held_bp_cash"]
                            async with sessions() as session:
                                budget = (await session.execute("SELECT option_recovery_required FROM account_exposure_budget WHERE account_key=:key",
                                    {"key": scope.key})).mappings().first()
                                assert budget["option_recovery_required"]
                            # Production renews in its independent heartbeat
                            # loop while these explicit integration steps run.
                            await guardian.heartbeat(recovered)
                            recovery_dispatched, recovery_ack = await work_and_dispatch(identity)
                            recovered = await repository.get(identity, target)
                            assert recovered.close_authorization is not None, recovered.health_reasons
                            recovery_close = recovered.close_authorization.command
                            assert recovery_close.order_group.groups == 2 and recovery_close.order_group.intent_id == recovered.recovery.close_intent_id
                            assert ALLOCATION_CHANGED not in recovered.orders_evidence.ownership.quality_reasons
                            assert recovery_dispatched == recovery_close
                            async with sessions() as session:
                                proof_row = (await session.execute("SELECT payload FROM option_allocation_reconciliation WHERE account_key=:key AND session_id=:id",
                                    {"key": scope.key, "id": identity})).mappings().first()
                                from src.orders.options_ownership import payload
                                proof = ProtectionAllocationReceipt.model_validate(payload(proof_row["payload"]))
                                assert len(proof.changes) == 2 and all(fill.revision == 2 and fill.is_bust for fill in proof.current_fills)
                                changed_allocations = (await session.execute("""SELECT released_consumed_contracts,reconciled_consumed_contracts,
                                    consumption_receipt_hash FROM option_close_allocation WHERE consumption_receipt_hash=:hash""",
                                    {"hash": proof.receipt_hash})).mappings().all()
                                assert len(changed_allocations) == 2
                                assert all(item["released_consumed_contracts"] == 1 and item["reconciled_consumed_contracts"] == 0 for item in changed_allocations)
                            for index, leg in enumerate(recovery_close.order_group.legs):
                                await record(groups, fills, target, recovery_close, leg_index=index, quantity=2,
                                    fill_id=f"late-recovery-close-{index}")
                                actual[leg.leg_id] = 0
                            recovered_native = market.native.order_records[recovery_ack.native["parent_order_ref"]]
                            recovered_native.update(status="filled", updated_at=utc_string(datetime.now(timezone.utc)))
                            for leg in recovered_native["legs"]: leg["filled_qty"] = leg["qty"]
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            # The fixture drives both production loops manually.
                            await guardian.run_once()
                            await guardian.observe_once()
                            recovered = await repository.get(identity, target)
                            assert recovered.session.status == "CLOSED", recovered.health_reasons
                            assert (await exposure.get(scope, recovered.reservation_id))["status"] == "RELEASED"
                            assert not (await orders.recoveries(target)).items
                            async with sessions() as session:
                                budget = (await session.execute("SELECT option_recovery_required FROM account_exposure_budget WHERE account_key=:key",
                                    {"key": scope.key})).mappings().first()
                                assert not budget["option_recovery_required"]
                            # Original residual recovery: stop the incomplete
                            # opening, close its matched group, then buy back its short tail.
                            await refresh_budget(refresh=True)
                            residual_request = copy(entry_request, command_id="residual-entry-" + str(uuid4()),
                                round_id=entry_request.round_id + "-residual", order_group_id=entry_request.order_group_id + "-residual",
                                intent_id=entry_request.intent_id + "-residual")
                            residual_prepared = await entry_client.prepare(residual_request)
                            residual_open = residual_prepared.protection.entry_authorization.command
                            residual_id = residual_prepared.protection.session.protection_session_id
                            await options.submit_group(residual_open)
                            residual_ack = await orders_app.state.option_group_service.dispatch(residual_open)
                            for index, quantity in enumerate((1, 2)):
                                await record(groups, fills, target, residual_open, leg_index=index, quantity=quantity,
                                    fill_id=f"residual-open-{index}")
                                actual[spec.legs[index].leg_id] = quantity * spec.legs[index].ratio
                            residual_native = market.native.order_records[residual_ack.native["parent_order_ref"]]
                            residual_native["status"] = "partially_filled"
                            residual_native["updated_at"] = utc_string(datetime.now(timezone.utc))
                            for index, leg in enumerate(residual_native["legs"]): leg["filled_qty"] = str((1, 2)[index])
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            await guardian.observe_once()
                            reducing = await repository.get(residual_id, target)
                            # Deadline cancellation can precede residual intent
                            # creation by one worker iteration. In both cases the
                            # opening must cancel before any reducing order.
                            assert reducing.session.status == 'RESIDUAL_EXPOSURE', reducing.health_reasons
                            assert (await groups.details(target, residual_open.order_group.order_group_id))["order_group"]["status"] == "CANCEL_PENDING"
                            await orders_app.state.option_group_service.run_once()
                            assert market.native.cancellations[-1] == residual_ack.native["parent_order_ref"]
                            residual_native["status"] = "canceled"
                            residual_native["updated_at"] = utc_string(datetime.now(timezone.utc))
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            for expected_action in ("CLOSE", "REDUCE_RESIDUAL"):
                                await guardian.run_once()
                                reduction_dispatched, reduction_ack = await work_and_dispatch(residual_id)
                                reducing = await repository.get(residual_id, target)
                                assert reducing.residual_exit and reducing.active_close_intent_id, reducing.health_reasons
                                assert reducing.close_authorization is not None, reducing.health_reasons
                                reduction = reducing.close_authorization.command
                                assert reduction.order_group.action == expected_action and reduction.order_group.groups == 1
                                if expected_action == "REDUCE_RESIDUAL":
                                    assert [leg.position_intent for leg in reduction.order_group.legs] == ["BUY_TO_CLOSE"]
                                assert reducing.replacement_receipt.request.purpose == "FLATTEN"
                                assert reduction_dispatched == reduction
                                for index, leg in enumerate(reduction.order_group.legs):
                                    await record(groups, fills, target, reduction, leg_index=index, quantity=1,
                                        fill_id=f"residual-{expected_action}-{index}")
                                    actual[leg.leg_id] += 1 if leg.side == "BUY" else -1
                                reduced_native = market.native.order_records[reduction_ack.native["parent_order_ref"]]
                                reduced_native["status"] = "filled"
                                reduced_native["updated_at"] = utc_string(datetime.now(timezone.utc))
                                for leg in reduced_native.get("legs", [reduced_native]): leg["filled_qty"] = leg["qty"]
                                await market.orders_runner.reconcile_options(reconcile_query)
                                await consume_native_orders()
                            await guardian.run_once()
                            await guardian.observe_once()
                            completed_residual = await repository.get(residual_id, target)
                            assert completed_residual.session.status == "CLOSED", completed_residual.health_reasons
                            assert not any(actual.values()) and len(market.native.submitted) == 8
                            assert (await exposure.get(scope, residual_open.order_group.reservation_id))["status"] == "RELEASED"
                            # Original emergency path: an inherited working close must
                            # terminate before Orders alone sends the remaining exit.
                            await refresh_budget(refresh=True)
                            start_body["expected_version"] = (await local.repository.read(spec.basket_id, subject))["resource_version"]
                            from ati_shared_sdk.common.options.models import StartBasket
                            emergency_start = await local.start(spec.basket_id, StartBasket.model_validate(start_body), subject, "start-emergency")
                            round_id = emergency_start["round_id"]
                            await local.run_once()
                            emergency_prepared = OptionEntryPrepared.model_validate((await local.repository.round(round_id))["preparation"])
                            emergency_open = emergency_prepared.protection.entry_authorization.command
                            emergency_id = emergency_prepared.protection.session.protection_session_id
                            await options.submit_group(emergency_open)
                            emergency_open_ack = await orders_app.state.option_group_service.dispatch(emergency_open)
                            for index, leg in enumerate(emergency_open.order_group.legs):
                                await record(groups, fills, target, emergency_open, leg_index=index, quantity=2,
                                    fill_id=f"emergency-open-{index}")
                                actual[leg.leg_id] = 2 if leg.side == "BUY" else -2
                            emergency_native_open = market.native.order_records[emergency_open_ack.native["parent_order_ref"]]
                            emergency_native_open.update(status="filled", updated_at=utc_string(datetime.now(timezone.utc)))
                            for leg in emergency_native_open["legs"]: leg["filled_qty"] = leg["qty"]
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            await guardian.run_once()
                            await guardian.observe_once()
                            emergency_details = await repository.get(emergency_id, target)
                            old_authority = emergency_details.close_authorization
                            assert old_authority is not None, dict(health=emergency_details.health_reasons,
                                market=emergency_details.market_evidence.model_dump(mode='json') if emergency_details.market_evidence else None)
                            inherited_ack = await orders_app.state.option_group_service.dispatch(old_authority.command)
                            await consume_native_orders()
                            lease = await orders.writer_lease(emergency_id, target)
                            emergency_values = {"expected_writer_version": lease.resource_version, "confirmed": True}
                            busy = await user_control("emergency-close", emergency_values, "emergency-confirm", expected_status=409)
                            assert busy["error"]["code"] == "WRITER_LEASE_BUSY"
                            async with sessions() as session:
                                await session.execute("UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE session_id=:id",
                                    {"id": emergency_id})
                            original_risk = orders_app.state.option_group_service.risk
                            orders_app.state.option_group_service.risk = None
                            takeover_control = await user_control("emergency-close", emergency_values, "emergency-confirm")
                            assert takeover_control["phase"] == "SUCCEEDED", takeover_control
                            takeover = OptionEmergencyRequest.model_validate(takeover_control["backend"]["request"])
                            assert takeover.user_authorization.subject_id == subject
                            taken = OptionEmergencyState.model_validate(takeover_control["result"])
                            assert taken.lease.guardian_epoch == lease.guardian_epoch + 1
                            assert taken.details.session.active_close_group_id == old_authority.command.order_group.order_group_id
                            assert await options.emergency_close(emergency_id, takeover) == taken
                            with pytest.raises(OptionDomainError, match="EMERGENCY_WRITER_ACTIVE"):
                                await orders.claim_writer(emergency_id, WriterLeaseClaim(context=target,
                                    guardian_instance_id="returning-guardian", command_id="cannot-reclaim-emergency"))
                            with pytest.raises(OptionDomainError, match="CLOSE_PERMIT_MISMATCH"):
                                await orders_app.state.option_group_service.authorize_dispatch(old_authority.command)
                            await emergency.run_once()
                            await orders_app.state.option_group_service.run_once()
                            assert market.native.cancellations[-1] == inherited_ack.native["parent_order_ref"]
                            assert len(market.native.submitted) == 10
                            inherited_native = market.native.order_records[inherited_ack.native["parent_order_ref"]]
                            inherited_native.update(status="canceled", updated_at=utc_string(datetime.now(timezone.utc)))
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            # Delay projection past the account TTL, then take
                            # the real fresh Orders snapshot. The worker must retain a
                            # typed reason and roll back allocation release, not
                            # crash with a Pydantic error or issue a stale receipt.
                            from src.orders import options_terminal as terminal_module
                            terminal_project = terminal_module.project_ownership
                            projection_delays = 0
                            async def delayed_terminal_project(session, context):
                                nonlocal projection_delays
                                projection_delays += 1
                                await asyncio.sleep(5.05)
                                return await terminal_project(session, context)
                            async def replacement_state():
                                async with sessions() as session:
                                    allocations = (await session.execute('SELECT * FROM option_close_allocation WHERE group_id=:id ORDER BY lot_id',
                                        {'id': old_authority.command.order_group.order_group_id})).mappings().all()
                                    receipts = (await session.execute('SELECT receipt_hash FROM option_close_reconciliation WHERE group_id=:id ORDER BY receipt_hash',
                                        {'id': old_authority.command.order_group.order_group_id})).mappings().all()
                                    return [dict(row) for row in allocations], [dict(row) for row in receipts]
                            before_expiry = await replacement_state()
                            with patch.object(terminal_module, 'project_ownership', delayed_terminal_project):
                                await emergency.run_once()
                            assert projection_delays == 1
                            assert (await options.emergency_status(emergency_id, target)).blocking_reason == 'ACCOUNT_SNAPSHOT_STALE'
                            assert await replacement_state() == before_expiry
                            assert len(market.native.submitted) == 10
                            async def refresh_emergency():
                                for _ in range(3):
                                    await emergency.run_once()
                                    status = await options.emergency_status(emergency_id, target)
                                    if status.blocking_reason != 'ACCOUNT_SNAPSHOT_STALE':
                                        return
                                pytest.fail('Emergency account evidence stayed stale after three fresh observations')
                            dispatched_emergency, emergency_ack = await work_and_dispatch(emergency_id, refresh_emergency)
                            exiting = await options.emergency_status(emergency_id, target)
                            assert exiting.blocking_reason is None, exiting.blocking_reason
                            emergency_close = exiting.details.close_authorization.command
                            assert emergency_close.order_group.groups == 2
                            assert emergency_close.order_group.intent_id == old_authority.command.order_group.intent_id
                            assert dispatched_emergency == emergency_close
                            for index, leg in enumerate(emergency_close.order_group.legs):
                                await record(groups, fills, target, emergency_close, leg_index=index, quantity=2,
                                    fill_id=f"emergency-close-{index}")
                                actual[leg.leg_id] = 0
                            emergency_native_close = market.native.order_records[emergency_ack.native["parent_order_ref"]]
                            emergency_native_close.update(status="filled", updated_at=utc_string(datetime.now(timezone.utc)))
                            for leg in emergency_native_close["legs"]: leg["filled_qty"] = leg["qty"]
                            await market.orders_runner.reconcile_options(reconcile_query)
                            await consume_native_orders()
                            await emergency.run_once()
                            completed_emergency = await options.emergency_status(emergency_id, target)
                            assert completed_emergency.phase == "CLOSED", completed_emergency.blocking_reason
                            assert completed_emergency.details.terminal_receipt is not None
                            assert (await exposure.get(scope, emergency_open.order_group.reservation_id))["status"] == "COMMITTED"
                            orders_app.state.option_group_service.risk = original_risk
                            await guardian.run_once()
                            await guardian.observe_once()
                            assert (await repository.get(emergency_id, target)).session.status == "CLOSED"
                            assert (await exposure.get(scope, emergency_open.order_group.reservation_id))["status"] == "RELEASED"
                            await local.run_once()
                            assert (await local.repository.round(round_id))["state"] == "CLOSED"
                            from src.options_service.research import LocalResearchService
                            from ati_shared_sdk.common.options.models import FeeRevision
                            from ati_shared_sdk.common.options.research_exchange import sample_projection
                            peer_http = httpx.AsyncClient(transport=cloud_peer.transport(paired_exchange) if cloud_peer else httpx.MockTransport(paired_exchange))
                            exchange = OptionExchangeClient("http://paired-studio", pairing_token="fixture-pairing-only", client=peer_http)
                            local.research = LocalResearchService(local, exchange, verifier.audience, subject)
                            writer_app = local_options_app(local, jwt_secret="local-fixture-only", worker_enabled=False)
                            async with options_http_client(writer_app, "http://options",
                                    headers={"Authorization": "Bearer " + authorization}) as writer_http:
                                status = await writer_http.get("/options-api/v1/rounds/" + round_id + "/writer")
                                assert status.status_code == 200 and status.json()["emergency"]["phase"] == "CLOSED", status.text
                                consent_path = "/options-api/v1/consent"
                                initial = await writer_http.get(consent_path)
                                assert initial.status_code == 200 and initial.json()["resource_version"] == 0
                                assert initial.json()["pairing"]["environment"] == "PAPER" and initial.json()["pairing"]["connection_status"] == "NOT_PROBED"
                                await local.research.run_once()
                                assert not research_consents and not research_batches
                                enabled = dict(expected_version=0, enabled=True, scopes=["ROUND_FACTS", "FEES", "EXECUTION_QUALITY"])
                                consent_response = await writer_http.post(consent_path, headers={"Idempotency-Key": "research-enable"}, json=enabled)
                                assert consent_response.status_code == 202, consent_response.text
                                assert (await writer_http.post(consent_path, headers={"Idempotency-Key": "research-enable"}, json=enabled)).json() == consent_response.json()
                                for _ in range(8):
                                    async with sessions() as session:
                                        await session.execute("UPDATE option_local_research_consent SET next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope", {"scope": local.research.scope})
                                    await local.research.run_once()
                                    if research_batches:
                                        break
                                async with sessions() as session:
                                    producer_status = (await session.execute("SELECT round_id,last_error FROM option_local_research_round WHERE scope_hash=:scope", {"scope": local.research.scope})).mappings().all()
                                assert research_batches, producer_status
                                actual_event = research_batches[0].events[0]
                                assert actual_event.sample.status == "CLOSED"
                                assert actual_event.sample.selection_id == selection.selection_id
                                assert actual_event.details.actual_fills
                                assert {item.source for item in actual_event.details.actual_fills} == {"ALPACA"}
                                sample_projection(actual_event, selection)
                                acknowledged = (await writer_http.get(consent_path)).json()
                                assert acknowledged["delivery_ack"]["status"] == "ACCEPTED" and acknowledged["pending_count"] == 0
                                batches_path = '/options-api/v1/research/batches'
                                batch_list = await writer_http.get(batches_path, params={'limit':1})
                                assert batch_list.status_code == 200, batch_list.text
                                assert len(batch_list.json()['items']) == 1 and batch_list.json()['items'][0]['state'] == 'ACKED'
                                assert not {'payload','batch','ack'}.intersection(batch_list.json()['items'][0])
                                batch_summary = batch_list.json()['items'][0]
                                batch_id = batch_summary['batch_id']
                                assert batch_summary['round_id'] == actual_event.sample.round_id
                                assert batch_summary['plan_version'] == spec.plan_version
                                batch_filters = dict(state='ACKED', round_id=batch_summary['round_id'], basket_id=batch_summary['basket_id'],
                                    plan_id=batch_summary['plan_id'], plan_version=batch_summary['plan_version'],
                                    underlying=batch_summary['underlying'], **{key:batch_summary['execution_target'][key]
                                        for key in ('broker','environment','account_id')},
                                    from_date=batch_summary['created_at'][:10], to_date=batch_summary['created_at'][:10],
                                    template_id=batch_summary['template_pins'][0]['template_id'] if batch_summary['template_pins'] else 'CUSTOM')
                                if batch_summary['template_pins']:
                                    batch_filters['template_version'] = batch_summary['template_pins'][0]['version']
                                filtered_batches = await writer_http.get(batches_path, params=batch_filters)
                                assert filtered_batches.status_code == 200, filtered_batches.text
                                assert [item['batch_id'] for item in filtered_batches.json()['items']] == [batch_id]
                                assert not (await writer_http.get(batches_path, params={**batch_filters,'plan_version':spec.plan_version+10})).json()['items']
                                csv_batches = await writer_http.get(batches_path+'/export', params=batch_filters)
                                assert csv_batches.status_code == 200, csv_batches.text
                                exported_batches = list(csv.DictReader(io.StringIO(csv_batches.text.lstrip('\ufeff'))))
                                assert len(exported_batches) == 1 and exported_batches[0]['batch_id'] == batch_id
                                assert exported_batches[0]['report_as_of'] == csv_batches.headers['x-options-as-of']
                                assert json.loads(exported_batches[0]['report_filters']) == batch_filters
                                assert not {'payload','batch','ack'}.intersection(exported_batches[0])
                                assert (await writer_http.get(batches_path+'/export', headers={'Authorization':'Bearer '+foreign})).status_code == 403
                                batch_details = await writer_http.get(batches_path + '/' + batch_id)
                                assert batch_details.status_code == 200, batch_details.text
                                assert batch_details.json()['batch']['batch_id'] == batch_details.json()['ack']['batch_id'] == batch_id
                                assert (await writer_http.get(batches_path + '/' + batch_id, headers={'Authorization':'Bearer '+foreign})).status_code == 403
                                # Resume the same producer; unchanged facts keep
                                # their revision. A real Orders fee update restates it.
                                local.research = LocalResearchService(local, exchange, verifier.audience, subject)
                                async def poll_research_round():
                                    async with sessions() as session:
                                        await session.execute("INSERT IGNORE INTO option_local_research_round (scope_hash,round_id) SELECT :scope,r.round_id FROM option_local_round r JOIN option_local_basket b ON b.basket_id=r.basket_id WHERE b.subject=:subject", {"scope": local.research.scope, "subject": subject})
                                        await session.execute("UPDATE option_local_research_round SET next_attempt_at=DATE_ADD(UTC_TIMESTAMP(6), INTERVAL 1 HOUR) WHERE scope_hash=:scope", {"scope": local.research.scope})
                                        await session.execute("UPDATE option_local_research_round SET next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope AND round_id=:round", {"scope": local.research.scope, "round": actual_event.sample.round_id})
                                        await session.execute("UPDATE option_local_research_consent SET next_attempt_at=UTC_TIMESTAMP(6) WHERE scope_hash=:scope", {"scope": local.research.scope})
                                    await local.research.run_once()
                                await poll_research_round()
                                assert len(research_batches) == 1, [(event.sample.round_id, event.sample.revision) for batch in research_batches for event in batch.events]
                                fee_fill = actual_event.details.actual_fills[0]
                                original_fee = next((fee for fee in actual_event.details.fee_revisions if fee.fill_id == fee_fill.fill_id), None)
                                fee = FeeRevision(fill_id=fee_fill.fill_id, revision=original_fee.revision + 1 if original_fee else 1,
                                    fee_cash="0.71", currency="USD", status="FINAL", effective_at=fee_fill.effective_at)
                                before_fee_projection = await local.performance.refresh(round_id, subject)
                                await fills.record_fee(target, fee=fee, raw_ref="fixture-research-fee")
                                after_fee_projection = await local.performance.refresh(round_id, subject)
                                assert after_fee_projection['financial_sequence'] > before_fee_projection['financial_sequence']
                                assert (await workspace_facts())["stage"] == "archive"
                                revised_report = await writer_http.get('/options-api/v1/performance', params={'view':'rounds','basket_id':spec.basket_id})
                                assert revised_report.status_code == 200, revised_report.text
                                assert sum(item['round_id']==round_id for item in revised_report.json()['items']) == 1
                                await poll_research_round()
                                assert len(research_batches) == 2
                                corrected = research_batches[-1].events[0]
                                assert corrected.sample.source_event_id == actual_event.sample.source_event_id
                                assert corrected.sample.round_id == actual_event.sample.round_id and corrected.sample.revision == actual_event.sample.revision + 1
                                assert fee in corrected.details.fee_revisions
                                sample_projection(corrected, selection)
                                newest_batch = (await writer_http.get(batches_path, params={'limit':1,'state':'ACKED'})).json()
                                assert newest_batch['next_cursor'] and newest_batch['items'][0]['revision'] == corrected.sample.revision
                                wrong_batch_cursor = await writer_http.get(batches_path, params={'state':'ACKED','underlying':'QQQ','cursor':newest_batch['next_cursor']})
                                assert wrong_batch_cursor.status_code == 422 and 'QUERY_CURSOR_INVALID' in wrong_batch_cursor.text
                                previous_batch = await writer_http.get(batches_path, params={'limit':1,'state':'ACKED','cursor':newest_batch['next_cursor']})
                                assert previous_batch.status_code == 200 and previous_batch.json()['items'][0]['batch_id'] != newest_batch['items'][0]['batch_id']
                                revoked = await writer_http.post(consent_path, headers={"Idempotency-Key": "research-revoke"},
                                    json=dict(expected_version=1, enabled=False, scopes=[]))
                                assert revoked.status_code == 202, revoked.text
                                await local.research.run_once()
                                assert research_consents[-1].revision == 2 and not research_consents[-1].enabled
                                assert len(research_batches) == 2
                                assert (await writer_http.get(consent_path)).json()["resource_version"] == 2
                            await peer_http.aclose()
                            assert not any(actual.values()) and len(market.native.submitted) == 11
                            if cloud_peer:
                                projection = await cloud_peer.projection()
                                assert projection['receipt_statuses'] == ['RECEIVED', 'REVIEWED', 'ACCEPTED_AS_DRAFT']
                                assert projection['rounds'] == 1 and len(projection['facts']) == 2
                                assert all(item['state'] == 'ACCEPTED' for item in projection['facts'])
                                assert projection['facts'][-1]['revision'] == corrected.sample.revision
                                assert projection['consent_enabled'] is False
                                print('CLOUD_LOCAL_HTTP original flow: three receipts, one round, fee revision and consent revocation')
                            event_feed = await LocalOptionsRepository(sessions).events.feed(subject, limit=200)
                            assert any(item["event"]["event_type"] == "round.state" and
                                item["event"]["payload"]["state"] == "CLOSED" for item in event_feed["items"])
                finally:
                    if cloud_peer:
                        await cloud_peer.close()
                    async with sessions() as session:
                        await session.execute("DELETE FROM option_local_event WHERE JSON_UNQUOTE(JSON_EXTRACT(payload,'$.execution_target.account_id'))=:account", {"account": target.account_id})
                        await session.execute("DELETE FROM option_local_event_cursor WHERE subject=:subject AND NOT EXISTS (SELECT 1 FROM option_local_event WHERE subject=:subject)", {"subject": spec.confirmation.confirmed_by})
                        research_scopes = (await session.execute("SELECT scope_hash FROM option_local_research_consent WHERE subject=:subject", {"subject": spec.confirmation.confirmed_by})).mappings().all()
                        for research_scope in research_scopes:
                            await session.execute("DELETE FROM option_local_event WHERE JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id'))=:scope OR JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id')) IN (SELECT round_id FROM option_local_research_round WHERE scope_hash=:scope)", {"scope": research_scope["scope_hash"]})
                            for table in ("option_local_research_outbox", "option_local_research_round", "option_local_research_consent_version"):
                                await session.execute(f"DELETE FROM {table} WHERE scope_hash=:scope", {"scope": research_scope["scope_hash"]})
                            await session.execute("DELETE FROM option_local_research_consent WHERE scope_hash=:scope", {"scope": research_scope["scope_hash"]})
                        for table in ("option_local_performance", "option_local_draft", "option_local_proposal", "option_local_day", "option_local_grant", "option_local_control", "option_local_operation", "option_local_round", "option_local_plan", "option_local_origin"):
                            await session.execute(f"DELETE FROM {table} WHERE basket_id IN (SELECT basket_id FROM option_local_basket WHERE account_key=:key)", {"key": scope.key})
                        await session.execute("DELETE FROM option_local_basket WHERE account_key=:key", {"key": scope.key})
                        # RECEIVED imports do not yet have an account context.
                        import_rows = (await session.execute("SELECT import_id,payload FROM option_local_import WHERE subject=:subject", {"subject": spec.confirmation.confirmed_by})).mappings().all()
                        for imported in import_rows:
                            bundle_id = json.loads(imported["payload"])["bundle"]["bundle_id"]
                            await session.execute("DELETE FROM option_local_delivery WHERE event_id IN (SELECT event_id FROM option_local_outbox WHERE JSON_UNQUOTE(JSON_EXTRACT(payload,'$.bundle_id'))=:bundle)", {"bundle": bundle_id})
                            await session.execute("DELETE FROM option_local_outbox WHERE JSON_UNQUOTE(JSON_EXTRACT(payload,'$.bundle_id'))=:bundle", {"bundle": bundle_id})
                            for table in ("option_local_import_operation", "option_local_import_review"):
                                await session.execute(f"DELETE FROM {table} WHERE import_id=:id", {"id": imported["import_id"]})
                            await session.execute("DELETE FROM option_local_exchange_pull_item WHERE import_id=:id", {"id": imported["import_id"]})
                            await session.execute("DELETE FROM option_local_event WHERE JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id'))=:id", {"id": imported["import_id"]})
                            await session.execute("DELETE FROM option_local_import WHERE import_id=:id", {"id": imported["import_id"]})
                        await session.execute("DELETE FROM option_local_exchange_pull WHERE subject=:subject AND NOT EXISTS (SELECT 1 FROM option_local_exchange_pull_item WHERE scope_hash=option_local_exchange_pull.scope_hash)", {"subject": spec.confirmation.confirmed_by})
                        await session.execute("DELETE FROM option_local_event WHERE subject=:subject", {"subject": spec.confirmation.confirmed_by})
                        await session.execute("DELETE FROM option_local_event_cursor WHERE subject=:subject", {"subject": spec.confirmation.confirmed_by})
                        for table in ("option_entry_resolution", "option_entry_policy_definition", "broker_option_cancel", "broker_option_lifecycle_evidence", "broker_option_dispatch", "option_entry_replacement", "option_protection_command", "option_protection_session", "option_account_outbox", "option_account_fee", "option_account_lifecycle", "option_account_snapshot", "option_account_broker_observation", "option_account_cursor"):
                            await session.execute(f"DELETE FROM {table} WHERE account_key=:key", {"key": scope.key})
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(prefix='ati-original-model-flow-') as source_directory:
        asyncio.run(scenario())
