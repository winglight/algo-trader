"""Independent same-contract strategies through native accounting, HTTP and EE."""
from copy import deepcopy
from dataclasses import replace
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient, OrdersClientResponseError
from ati_shared_sdk.common.risk.models import RiskRule
from src.orders.models import OrderRecord, OrderSide, OrderStatus, OrderType
from src.orders.config import OrdersServiceSettings
from src.orders.routes.orders import router, _record_payload, OrderSubmissionPayload
from src.orders.service import OrderExecutionService, OrderSubmission, OrderExecutionError
from src.orders.performance_service import PerformanceService
from src.orders.strategy_positions import owned_close_scope, StrategyPositionError, admit_strategy_entry
from src.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import SpecEEStateStore, SpecRiskRuntimeRegistry
from src.risk_service.state import RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor
from src.risk_service.strategy_positions import RecentOwnershipFailure, contexts, invalidate, scope
from tests.orders.performance_fixtures import FactsRepository, execution
from tests.risk_service.test_multi_deployment_position_owner import runtime, OPENED


def fact(identifier, order, owner, quantity, price, *, side="BUY", effect="OPEN", at=OPENED, links=None):
    row = execution(identifier, order, side, quantity, price, f"spec-deployment:{owner.metadata['deploymentId']}", .1)
    row.update(symbol="MNQ", instrument_id="conid:815824267", sec_type="FUT", local_symbol="MNQZ6",
               workflow_id=owner.workflow_id, spec_hash=owner.spec_hash, fill_time=at.isoformat(),
               raw_payload={"position_effect": effect, "contract_id": 815824267},
               entry_order_links=links or [])
    row.update(status="Filled", quantity=quantity, order_type="MKT", avg_fill_price=price)
    return row


class Client(AsyncOrdersClient):
    def __init__(self, app):
        super().__init__("http://orders", transport=httpx.ASGITransport(app=app))
        self.submissions = []

    async def submit_order(self, submission):
        self.submissions.append(submission)
        return {"id": 900 + len(self.submissions), "status": "Submitted"}

    async def list_orders(self, params):
        if params.get("status") or params.get("command_id"):
            return {"items": [], "total": 0}  # No active orders in this fixture.
        rows = [_record_payload(OrderRecord.from_row(row)) for row in self.repo.rows]
        return {"items": rows, "total": len(rows)}


def native_broker(repo):
    async def get_positions():
        seen = set()
        quantity = 0
        for row in repo.rows:
            identifier = row["adapter_execution_id"]
            if identifier in seen:
                continue
            seen.add(identifier)
            quantity += row["execution_quantity"] * (1 if row["side"] == "BUY" else -1)
        return [SimpleNamespace(symbol="MNQ", account="DU1", contract_id=815824267,
                                local_symbol="MNQZ6", position=quantity)]
    return SimpleNamespace(get_positions=get_positions)


async def setup(*, atr_b=False, period_b=14):
    a, b = runtime(6), runtime(44, atr=atr_b)
    b.exit_engine_spec.strategy_ee_spec.layers.risk[0].params["atrPeriod"] = period_b
    registry = SpecRiskRuntimeRegistry()
    registry.register(a)
    registry.register(b)
    repo = FactsRepository([fact("a", 1, a, 1, 100), fact("b", 2, b, 2, 200)])
    app = FastAPI()
    app.state.order_repository = repo
    app.include_router(router)
    @app.get("/healthz")
    async def health():
        return {"status": "ok"}
    client = Client(app)
    client.repo = repo
    client.broker = native_broker(repo)
    app.state.order_service = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
    async def get_order(identifier):
        row = next((row for row in repo.rows if row["id"] == identifier), None)
        return OrderRecord.from_row(row) if row else None
    repo.get_by_id = get_order
    store = RiskStateStore(position_epsilon=1e-6)
    await store.update_positions({"positions": [{"symbol": "MNQ", "position": 3, "avg_cost": 500 / 3,
        "account": "DU1", "local_symbol": "MNQZ6", "contract_id": 815824267, "sec_type": "FUT"}]})
    await store.update_price({"symbol": "MNQ", "last": 190})
    service = RiskService(RiskServiceSettings(), state_store=store, orders_client=client,
                          spec_runtime_registry=registry, spec_ee_state_store=SpecEEStateStore())
    service._is_submission_market_open = lambda *_: (True, None)
    context = PositionRiskContext(symbol="MNQ", quantity=3, avg_cost=500 / 3, market_price=190,
        account="DU1", local_symbol="MNQZ6", contract_id=815824267)
    return service, context, repo, client, a, b


@pytest.mark.asyncio
async def test_native_projection_http_preserves_each_strategy_cost_quantity_and_lifecycle():
    service, context, repo, client, a, b = await setup()
    try:
        owned = await contexts(service, context)
        assert {(row.position_owner_id, row.quantity, row.avg_cost) for row in owned} == {
            ("spec-deployment:6", 1, 100), ("spec-deployment:44", 2, 200)}
        assert len({row.position_lifecycle_id for row in owned}) == 2
        repo.rows.append(fact("partial", 3, a, .4, 190, side="SELL", effect="REDUCE",
                              links=[{"order_id": "1", "quantity": .4}]))
        context.quantity, context.avg_cost = 2.6, 460 / 2.6
        owned = await contexts(service, context, refresh=True)
        assert {row.position_owner_id: row.quantity for row in owned} == {
            "spec-deployment:6": .6, "spec-deployment:44": 2}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_asset_exit_is_only_used_for_the_unprotected_lot_and_keeps_its_order_identity():
    from src.risk_service.strategy_positions import summary

    service, context, repo, client, a, b = await setup()
    service._position_evaluation_session = AsyncMock(return_value="RTH")
    service._spec_runtime_registry.replace_for_symbol("MNQ", [a, replace(b, exit_engine_spec=None)])
    template = RiskRule(id="asset-template", symbol=None, rule_type="exit_template", notes="exit_config: " + json.dumps({
        "exit_mode": "fixed_rr", "stop_loss_mode": "offset", "take_profit_mode": "rr",
        "stop_loss_offset": 5, "take_profit_offset": 2,
    }))
    asset = RiskRule(id="MNQ:strategy_exit:1", symbol="MNQ", enabled=True, rule_type="strategy_exit",
                     notes='exit_config: {"template_id":"asset-template","stop_loss_mode":"inherit","take_profit_mode":"inherit"}')
    service.engine.upsert_rule(template)
    service.engine.upsert_rule(asset)
    context.market_price = 170
    try:
        rows = {row["deployment_id"]: row for row in await summary(service, "MNQ")}
        assert rows[6]["exit_level_source"] == "position" and not rows[6]["price_editable"]
        assert rows[44]["exit_level_source"] == "asset_ee" and not rows[44]["price_editable"]
        assert (rows[44]["stop_loss_price"], rows[44]["take_profit_price"]) == (195, 210)
        result = await service.evaluate_position(context)
        assert [event.rule_id for event in result] == [asset.id]
        (exit_order,) = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert (exit_order.deployment_id, exit_order.metrics_owner_id, exit_order.quantity) == (
            44, "spec-deployment:44", 2)
        assert exit_order.raw_payload["metadata"]["strategy_position_scope"]["entryLinks"] == [
            {"order_id": "2", "quantity": "2"}]
        service.engine.upsert_rule(replace(asset, enabled=False))
        assert await service.evaluate_position(context) == ()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_orders_working_stp_readback_drives_risk_summary_through_amend_and_cancellation():
    from src.orders.performance_service import CurrentPerformanceAccountScope
    from src.risk_service.position_protection import ee_state
    from src.risk_service.strategy_positions import summary
    from tests.orders.test_manual_protection_projection import native_stop

    service, context, repo, client, strategy, _ = await setup()
    try:
        for fill in repo.rows:
            fill.update(adapter_id="ibkr_paper", fill_adapter_id="ibkr_paper")
        initial = await contexts(service, context)
        lot = next(row for row in initial if row.position_owner_id == "spec-deployment:6")
        selected = CurrentPerformanceAccountScope("ibkr_paper", "fixture-paper", "fixture", "DU1", 1, "PAPER")
        repo.performance_account_scope_provider = AsyncMock(return_value=selected)
        stop = OrderRecord(
            id=51, adapter_id="ibkr_paper", account="DU1", symbol="MNQ", sec_type="FUT",
            contract_fingerprint=f"conid:{lot.contract_id}", metrics_owner_id=lot.position_owner_id,
            client_order_id="stp-ref", adapter_order_id="9", adapter_order_ref="88",
            status=OrderStatus.SUBMITTED, order_type=OrderType.STOP, side=OrderSide.SELL,
            order_source="risk", position_effect="CLOSE", entry_order_links=list(lot.position_entry_links),
            raw_payload={"metadata": {"managed_broker_stop": True, "strategy_position_scope": scope(lot)}},
        )
        repo.list_position_stop_candidates = AsyncMock(return_value=[stop])
        def broker_stop(price):
            update = native_stop(account="DU1", contract=lot.contract_id, side="SELL", price=price)
            update.adapter_id = "ibkr_paper"
            return update
        client.broker.request_open_orders = AsyncMock(return_value=[broker_stop(60)])
        service._position_protection.routing = AsyncMock(return_value=("ibkr_paper", "broker_stp"))
        risk = ee_state(service, strategy, lot).risk
        risk.current_stop_price = 60
        invalidate(service, "MNQ")

        async def read():
            rows = await summary(service, "MNQ")
            return next(row["confirmed_protection"] for row in rows if row["position_id"] == lot.position_lifecycle_id)

        assert (await read())["stop_loss_source"] == "broker_stp"
        risk.current_stop_price = 70
        pending = await read()
        assert pending["stop_loss_price"] == 60 and pending["saved_unconfirmed_stop_loss_price"] == 70

        client.broker.request_open_orders.return_value = [broker_stop(70)]
        invalidate(service, "MNQ")
        confirmed = await read()
        assert confirmed["stop_loss_price"] == 70 and "saved_unconfirmed_stop_loss_price" not in confirmed

        client.broker.request_open_orders.return_value = []
        invalidate(service, "MNQ")
        cancelled = await read()
        assert cancelled["stop_loss_price"] is None and cancelled["saved_unconfirmed_stop_loss_price"] == 70
        assert client.submissions == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    "strategy_position_flat_boundary_unavailable",
    {"code": "ACCOUNT_SCOPE_UNAVAILABLE", "reason": "UPSTREAM_UNAVAILABLE"},
    {"code": "ACCOUNT_SCOPE_UNAVAILABLE", "reason": "PROVIDER_TIMEOUT"},
    {"code": "STRATEGY_POSITIONS_BROKER_UNAVAILABLE", "reason": "timeout"},
])
async def test_unavailable_ownership_is_throttled_and_rechecked_after_a_fill(detail):
    service, context, repo, client, *_ = await setup()
    original_read = client.strategy_positions
    client.strategy_positions = AsyncMock(side_effect=[
        OrdersClientResponseError(503, detail),
        OrdersClientResponseError(503, detail),
    ])
    try:
        with pytest.raises(OrdersClientResponseError):
            await contexts(service, context)
        with pytest.raises(RecentOwnershipFailure) as cached:
            await contexts(service, context)
        assert cached.value.detail == detail
        assert client.strategy_positions.await_count == 1
        with pytest.raises(OrdersClientResponseError):
            await contexts(service, context, refresh=True)
        assert client.strategy_positions.await_count == 2
        invalidate(service, context.symbol)
        client.strategy_positions = original_read
        assert len(await contexts(service, context)) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_price_exit_closes_only_triggered_strategy_through_real_queue():
    service, context, repo, client, a, b = await setup()
    try:
        # A's 180 TP is crossed; B's 280 TP and 160 SL are not.
        await service.evaluate_position(context)
        await service.evaluate_position(context)
        (submission,) = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert submission.deployment_id == 6
        assert submission.quantity == 1
        assert submission.side == OrderSide.SELL
        metadata = submission.raw_payload["metadata"]
        assert metadata["strategy_position_scope"]["ownerId"] == "spec-deployment:6"
        assert metadata["strategy_position_scope"]["entryLinks"] == [{"order_id": "1", "quantity": "1"}]
        assert metadata["expected_position_opened_at"] == OPENED.isoformat()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_same_symbol_option_does_not_block_native_strategy_take_profit():
    service, context, repo, client, a, b = await setup()
    native_positions = client.broker.get_positions

    async def with_option():
        return [SimpleNamespace(symbol="MNQ", account="DU1", contract_id=999,
                                local_symbol="MNQ option", sec_type="FOP", position=1),
                *await native_positions()]

    client.broker.get_positions = with_option
    try:
        await service.evaluate_position(context)
        await service.evaluate_position(context)
        markets = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert len(markets) == 1
        close = markets[0]
        assert (close.deployment_id, close.side, close.quantity) == (6, OrderSide.SELL, 1)
        assert close.raw_payload["metadata"]["strategy_position_scope"]["entryLinks"] == [
            {"order_id": "1", "quantity": "1"}]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_partial_native_snapshot_keeps_healthy_exit_and_never_borrows_invalid_owner():
    service, context, repo, client, a, b = await setup()
    try:
        service._spec_runtime_registry.replace_for_symbol('MNQ', [a])
        owned = await contexts(service, context, refresh=True)
        assert [(row.position_owner_id, row.quantity) for row in owned] == [('spec-deployment:6', 1)]
        await service.evaluate_position(context)
        markets = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert len(markets) == 1
        assert markets[0].deployment_id == 6
        assert markets[0].quantity == 1
        assert markets[0].raw_payload['metadata']['strategy_position_scope']['ownerId'] == 'spec-deployment:6'
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_mnq_opening_fill_and_replay_dispatch_only_after_stop_crosses():
    service, context, repo, client, a, b = await setup()
    try:
        opening = repo.rows[0]
        repo.rows = []
        store = service._state_store
        monitor = RiskDataMonitor(RiskServiceSettings(), service, None, store)
        service.refresh_positions_from_account = AsyncMock(return_value=[])
        await monitor._recover_positions_after_fill({"symbol": "MNQ", "position_effect": "OPEN", "fill_delta": 0})
        assert not client.submissions

        repo.rows.append(opening)
        positions = await store.update_positions({"positions": [{
            "symbol": "MNQ", "position": 1, "avg_cost": 100, "account": "DU1",
            "local_symbol": "MNQZ6", "contract_id": 815824267, "sec_type": "FUT",
        }]})
        await store.update_price({
            "symbol": "MNQ", "local_symbol": "MNQZ6", "contract_id": 815824267,
            "last": 105, "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        service.refresh_positions_from_account.return_value = positions

        fill_payload = {"symbol": "MNQ", "position_effect": "OPEN", "fill_delta": 1}
        await monitor._recover_positions_after_fill(fill_payload)
        await monitor._recover_positions_after_fill(fill_payload)

        assert client.submissions == []
        summary = (await service.exit_engine_summary(symbol="MNQ"))["items"][0]["runtime"]
        assert summary["strategy_positions"][0]["stop_loss_price"] == 60

        context.quantity = 1
        context.avg_cost = 100
        context.market_price = 59
        await service.evaluate_position(context)
        await service.evaluate_position(context)

        (close,) = client.submissions
        assert (close.order_type, close.side, close.quantity, close.stop_price) == (
            OrderType.MARKET, OrderSide.SELL, 1, None)
        assert close.position_effect == "CLOSE"
        assert (close.deployment_id, close.local_symbol, close.contract_fingerprint) == (6, "MNQZ6", "conid:815824267")
        metadata = close.raw_payload["metadata"]
        assert metadata["reduce_only"] is True
        assert metadata["strategy_position_scope"]["entryLinks"] == [{"order_id": "1", "quantity": "1"}]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_summary_does_not_publish_one_strategy_targets_for_combined_inventory():
    service, context, repo, client, a, b = await setup()
    try:
        result = (await service.exit_engine_summary(symbol="MNQ"))["items"][0]["runtime"]
        assert result["stop_loss_price"] is None
        assert result["take_profit_price"] is None
        assert {(row["owner_id"], row["stop_loss_price"], row["take_profit_price"])
                for row in result["strategy_positions"]} == {
                    ("spec-deployment:6", 60, 180), ("spec-deployment:44", 160, 280)}
        pushed = service._build_exit_summary_push_payload({"items": [{"symbol": "MNQ", "runtime": result}]})
        assert len(pushed["items"][0]["runtime"]["strategy_positions"]) == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_same_price_reopen_cannot_inherit_old_targets_or_accept_old_exit_scope():
    service, context, repo, client, a, b = await setup()
    try:
        old = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:6")
        repo.rows.extend([fact("exit-a", 3, a, 1, 190, side="SELL", effect="CLOSE",
                               at=OPENED+timedelta(minutes=1), links=[{"order_id": "1", "quantity": 1}]),
                          fact("new-a", 4, a, 1, 100, at=OPENED+timedelta(minutes=2))])
        invalidate(service, "MNQ")
        current = next(row for row in await contexts(service, context) if row.position_owner_id == old.position_owner_id)
        assert current.position_lifecycle_id != old.position_lifecycle_id
        order = OrderRecord(symbol="MNQ", side=OrderSide.SELL, quantity=1, status=OrderStatus.PENDING_SUBMIT,
            order_type=OrderType.MARKET, account="DU1", adapter_id="ib", metrics_owner_id="spec-deployment:6",
            deployment_id=6, workflow_id=a.workflow_id, spec_hash=a.spec_hash,
            local_symbol="MNQZ6", contract_fingerprint="conid:815824267")
        with pytest.raises(StrategyPositionError, match="lifecycle_closed"):
            await owned_close_scope(OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker), order, scope(old))
        state = service._spec_ee_state_store
        previous = state.get_or_create(record=a, symbol="MNQ", quantity=1, avg_cost=100, side="long",
            position_opened_at=old.position_opened_at, position_lifecycle_id=old.position_lifecycle_id)
        previous.risk.current_stop_price = 170
        reopened = state.get_or_create(record=a, symbol="MNQ", quantity=1, avg_cost=100, side="long",
            position_opened_at=current.position_opened_at, position_lifecycle_id=current.position_lifecycle_id)
        assert reopened.risk.current_stop_price is None
    finally:
        await client.aclose()


def test_shared_workflow_deployments_have_distinct_registry_and_ee_state():
    a = runtime(6)
    b = deepcopy(a)
    b.metadata["deploymentId"] = 44
    registry = SpecRiskRuntimeRegistry()
    registry.register(a)
    registry.register(b)
    assert len(registry.records()) == 2
    assert registry.resolve_by_strategy_identity(symbol="MNQ", identities=["spec-deployment:6", a.strategy_id]) is a
    assert registry.resolve_by_strategy_identity(symbol="MNQ", identities=[a.strategy_id]) is None
    assert registry.resolve(workflow_id=a.workflow_id, strategy_id=a.strategy_id, spec_hash=a.spec_hash) is None
    state = SpecEEStateStore()
    first = state.get_or_create(record=a, symbol="MNQ", quantity=1, avg_cost=100, side="long")
    first.risk.current_stop_price = 90
    assert state.get_or_create(record=b, symbol="MNQ", quantity=1, avg_cost=100, side="long").risk.current_stop_price is None


@pytest.mark.asyncio
async def test_atr_periods_are_independent_on_shared_bar_subscription():
    service, context, repo, client, a, b = await setup(atr_b=True, period_b=21)
    a.exit_engine_spec = deepcopy(b.exit_engine_spec)
    a.exit_engine_spec.strategy_ee_spec.layers.risk[0].params["atrPeriod"] = 14
    bars = [{"timestamp": (OPENED+timedelta(minutes=5*i)).isoformat(),
             "high": 100+i, "low": 100, "close": 100} for i in range(1,31)]
    expected_14 = 17 + 6.5 * (13 / 14) ** 16
    expected_21 = 10 + 10 * (20 / 21) ** 9
    try:
        await service.update_strategy_atr_bars("MNQ", bars, source_timeframe="5m", target_timeframe="5m")
        assert await service._spec_atr_value(a, "MNQ") == pytest.approx(expected_14)
        assert await service._spec_atr_value(b, "MNQ") == pytest.approx(expected_21)
        await service.update_strategy_atr_bars("MNQ", bars[-1:], source_timeframe="5m", target_timeframe="5m")
        assert await service._spec_atr_value(b, "MNQ") == pytest.approx(expected_21)
        b.exit_engine_spec.strategy_ee_spec.runtime.timeframe = "15m"
        candidate = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:44")
        candidate.atr_value = expected_14
        await service._evaluate_spec_exit_decision(candidate)
        assert candidate.atr_value is None  # No substitution from A's 5m/14 ATR.
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_short_strategies_reduce_only_their_own_lots():
    service, context, repo, client, a, b = await setup()
    repo.rows = [fact("short-a", 1, a, 1, 200, side="SELL"), fact("short-b", 2, b, 2, 100, side="SELL")]
    context.quantity, context.avg_cost, context.market_price = -3, 400 / 3, 110
    await service._state_store.update_positions({"positions": [{"symbol": "MNQ", "position": -3,
        "avg_cost": 400 / 3, "account": "DU1", "local_symbol": "MNQZ6", "contract_id": 815824267, "sec_type": "FUT"}]})
    try:
        await service.evaluate_position(context)
        await service.evaluate_position(context)
        assert [(order.deployment_id, order.side, order.quantity) for order in client.submissions
                if order.order_type == OrderType.MARKET] == [(6, OrderSide.BUY, 1)]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_scale_in_rebases_only_its_owner_and_preserves_activated_protection():
    service, context, repo, client, a, b = await setup()
    try:
        before = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:6")
        state = service._spec_ee_state_store.get_or_create(record=a, symbol="MNQ", quantity=1, avg_cost=100,
            side="long", position_opened_at=before.position_opened_at, local_symbol=context.local_symbol,
            contract_id=context.contract_id, position_lifecycle_id=before.position_lifecycle_id)
        state.risk.current_stop_price, state.risk.initial_risk_points = 170, 40
        repo.rows.append(fact("add-a", 3, a, 1, 120, at=OPENED+timedelta(minutes=1)))
        context.quantity, context.avg_cost = 4, 155
        after = next(row for row in await contexts(service, context) if row.position_owner_id == before.position_owner_id)
        assert (after.quantity, after.avg_cost) == (2, 110)
        assert after.position_lifecycle_id == before.position_lifecycle_id
        assert after.position_opened_at == before.position_opened_at
        rebased = service._spec_ee_state_store.get_or_create(record=a, symbol="MNQ", quantity=2, avg_cost=110,
            side="long", position_opened_at=after.position_opened_at, local_symbol=context.local_symbol,
            contract_id=context.contract_id, position_lifecycle_id=after.position_lifecycle_id)
        assert (rebased.risk.current_stop_price, rebased.risk.initial_risk_points) == (170, 40)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_restart_restores_each_owners_initial_atr_and_protection_separately():
    service, context, repo, client, a, b = await setup()
    values = {}
    async def write(key, value, **kwargs):
        values[key] = value
        return True
    redis = SimpleNamespace(get=AsyncMock(side_effect=values.get), set=AsyncMock(side_effect=write))
    service._redis_manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
    try:
        owned = await contexts(service, context)
        for row in owned:
            record = service._resolve_spec_exit_record_for_position(row)
            state = service._spec_ee_state_store.get_or_create(record=record, symbol=row.symbol,
                quantity=row.quantity, avg_cost=row.avg_cost, side="long", position_opened_at=row.position_opened_at,
                local_symbol=row.local_symbol, contract_id=row.contract_id, position_lifecycle_id=row.position_lifecycle_id)
            state.risk.initial_atr = row.avg_cost / 10
            state.risk.current_stop_price = row.avg_cost - 5
            await service._persist_spec_ee_state(record=record, context=row)
        assert len(values) == 2
        service._spec_ee_state_store = SpecEEStateStore()
        for row in owned:
            record = service._resolve_spec_exit_record_for_position(row)
            await service._restore_spec_ee_state(record=record, context=row, strict=True)
            restored = service._spec_ee_state_store.get_or_create(record=record, symbol=row.symbol,
                quantity=row.quantity, avg_cost=row.avg_cost, side="long", position_opened_at=row.position_opened_at,
                local_symbol=row.local_symbol, contract_id=row.contract_id, position_lifecycle_id=row.position_lifecycle_id)
            assert restored.risk.initial_atr == row.avg_cost / 10
            assert restored.risk.current_stop_price == row.avg_cost - 5
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_final_admission_keeps_other_strategy_reservations_separate(unknown):
    service, context, repo, client, a, b = await setup()
    try:
        target = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:44")
        base = dict(symbol="MNQ", adapter_id="ib", account="DU1", local_symbol="MNQZ6", sec_type="FUT",
                    contract_fingerprint="conid:815824267", order_type=OrderType.MARKET)
        entries = [OrderRecord(**base, id=index, side=OrderSide.BUY, quantity=qty, filled_quantity=qty,
                               status=OrderStatus.FILLED, executed_at=OPENED) for index, qty in ((1,1),(2,2))]
        other_close = OrderRecord(**base, id=3, side=OrderSide.SELL, quantity=1, filled_quantity=0,
            status=OrderStatus.UNKNOWN if unknown else OrderStatus.SUBMITTED, reduce_only=True,
            entry_order_links=[{"order_id": "1", "quantity": 1}])
        pending = OrderRecord(**base, id=4, side=OrderSide.SELL, quantity=2, status=OrderStatus.PENDING_SUBMIT,
            deployment_id=44, workflow_id=b.workflow_id, spec_hash=b.spec_hash, metrics_owner_id="spec-deployment:44",
            entry_order_links=[{"order_id": "2", "quantity": 2}], reduce_only=True)
        repo.list_close_admission_orders = AsyncMock(return_value=[*entries, other_close, pending])
        orders = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
        orders._load_open_position = AsyncMock(return_value=SimpleNamespace(position=3))
        submission = OrderSubmission(symbol="MNQ", side=OrderSide.SELL, quantity=2, order_type=OrderType.MARKET,
            sec_type="FUT", account="DU1", local_symbol="MNQZ6", reduce_only=True,
            raw_payload={"contract_id":815824267, "metadata": {"strategy_position_scope":scope(target),
                "expected_position_opened_at":OPENED.isoformat()}})
        await orders._admit_close_submission(submission, pending, "ib")
        assert submission.quantity == 2
        # A second B close cannot consume A's unused/native position capacity.
        other_close.entry_order_links = [{"order_id":"2","quantity":1}]
        repo.update_fields = AsyncMock(return_value=pending)
        await orders._admit_close_submission(submission, pending, "ib")
        assert submission.quantity == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_native_guard_rejects_foreign_owner_and_legacy_annotations_cannot_reassign_it():
    service, context, repo, client, a, b = await setup()
    try:
        target = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:44")
        order = OrderRecord(id=10, symbol="MNQ", side=OrderSide.SELL, quantity=1, order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED, adapter_id="ib", account="DU1", metrics_owner_id="spec-deployment:6",
            deployment_id=6, workflow_id=a.workflow_id, spec_hash=a.spec_hash, local_symbol="MNQZ6",
            contract_fingerprint="conid:815824267", raw_payload={"metadata":{"strategy_position_scope":scope(target)}})
        orders = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
        with pytest.raises(StrategyPositionError, match="owner_mismatch"):
            await owned_close_scope(orders, order, scope(target))
        attribution = SimpleNamespace(as_persistence_payload=lambda: (_ for _ in ()).throw(AssertionError("legacy FIFO read")))
        assert await orders._persist_trade_attribution(order, attribution) is False
        assert order.metrics_owner_id == "spec-deployment:6"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_qualified_atr_does_not_cross_contracts_or_use_unqualified_cache():
    service, context, repo, client, a, b = await setup(atr_b=True)
    bars = [{"timestamp": (OPENED+timedelta(minutes=5*i)).isoformat(),
             "high":210, "low":190, "close":200} for i in range(16)]
    try:
        row = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:44")
        await service.update_strategy_atr_bars("MNQ", bars, source_timeframe="5m", target_timeframe="5m", contract_id=999)
        assert await service._spec_atr_value(b, "MNQ", row) is None
        await service.update_strategy_atr_bars("MNQ", bars, source_timeframe="5m", target_timeframe="5m", contract_id=815824267)
        assert await service._spec_atr_value(b, "MNQ", row) == 20
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_spec_refresh_during_evaluation_cannot_retarget_frozen_opening_scope():
    service, context, repo, client, a, b = await setup()
    try:
        row = next(row for row in await contexts(service, context) if row.position_owner_id == "spec-deployment:6")
        newer = deepcopy(a)
        newer.spec_hash = "newer-synthetic-spec"
        service._spec_runtime_registry.register(newer)
        assert service._resolve_spec_exit_record_for_position(row) is None
        owner, decision, _trace = await service._evaluate_spec_exit_decision(row)
        assert owner is None and decision is None
        assert not client.submissions
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_conflicting_native_fill_evidence_cannot_supply_targets():
    service, context, repo, client, a, b = await setup()
    repo.rows.append({**deepcopy(repo.rows[0]), "execution_price": 999})
    try:
        with pytest.raises(ValueError, match="native_evidence_incomplete"):
            await contexts(service, context)
        await service.evaluate_position(context)
        assert not client.submissions
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_same_deployment_add_on_cannot_replace_the_opening_spec_version():
    service, context, repo, client, a, b = await setup()
    newer = deepcopy(a)
    newer.spec_hash = "fixture-new-spec-hash"
    repo.rows.append(fact("new-spec-fill", 4, newer, 1, 100, at=OPENED+timedelta(minutes=5)))
    context.quantity = 4
    try:
        payload = await client.strategy_positions("MNQ")
        row = next(row for row in payload["positions"] if row["ownerId"] == "spec-deployment:6")
        assert row["issues"] == ["OPENING_SPEC_IDENTITY_CONFLICT"]
        with pytest.raises(ValueError, match="native_evidence_incomplete"):
            await contexts(service, context)
        assert not client.submissions
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_protection_recheck_compares_own_lots_within_the_broker_net_position():
    service, context, repo, client, a, b = await setup()
    service._account_client = object()
    service.refresh_positions_from_account = AsyncMock(return_value=await service._state_store.list_positions())
    try:
        own = (await contexts(service, context))[0]
        assert abs(own.quantity) < abs(context.quantity)
        assert await service._protective_position_is_current(own)
        repo.rows.append(fact("closed", 3, a, 1, 100, side="SELL", effect="CLOSE",
            at=OPENED+timedelta(minutes=1), links=[{"order_id":"1","quantity":1}]))
        # Even a lagging broker snapshot cannot keep the exhausted allocation alive.
        assert not await service._protective_position_is_current(own)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,expected", [("BUY", "allow_entry"), ("EXIT_LONG", "consumed")])
async def test_new_strategy_can_enter_without_managing_another_strategys_lots(action, expected):
    service, context, repo, client, a, b = await setup()
    newcomer = runtime(99, reverse=True)
    service._spec_runtime_registry.register(newcomer)
    service.refresh_positions_from_account = AsyncMock(return_value=await service._state_store.list_positions())
    payload = {"symbol":"MNQ", "workflowId":newcomer.workflow_id,"strategyId":newcomer.strategy_id,
        "specHash":newcomer.spec_hash,"deploymentId":99,"contractId":815824267,"localSymbol":"MNQZ6",
        "signals":[{"signalId":"fixture-new-strategy","action":action}]}
    try:
        result = await service.evaluate_strategy_signals(payload)
        assert result["results"][0]["disposition"] == expected
        assert not client.submissions
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_accountless_same_side_entry_uses_native_inventory_without_selecting_an_account():
    service, context, repo, client, a, b = await setup()
    repo.list_close_admission_orders = AsyncMock(return_value=[])
    orders = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
    order = OrderRecord(id=10, symbol="MNQ", side=OrderSide.BUY, quantity=1, order_type=OrderType.MARKET,
        status=OrderStatus.PENDING_SUBMIT, adapter_id="ib", account=None, metrics_owner_id="spec-deployment:99",
        deployment_id=99, workflow_id="fixture-new-workflow", spec_hash="fixture-new-hash", local_symbol="MNQZ6",
        contract_fingerprint="conid:815824267", position_effect="OPEN")
    try:
        await admit_strategy_entry(orders, order)
        assert order.account is None
        protective = OrderRecord(id=9, symbol="MNQ", side=OrderSide.SELL, quantity=2,
            status=OrderStatus.SUBMITTED, position_effect="CLOSE", order_type=OrderType.STOP,
            account="DU1", adapter_id="ib", local_symbol="MNQZ6", contract_fingerprint="conid:815824267",
            metrics_owner_id="spec-deployment:44")
        repo.list_close_admission_orders.return_value = [protective]
        await admit_strategy_entry(orders, order)  # Another owner's stop is not an opposing entry.
        repo.list_close_admission_orders.return_value = []
        order.side = OrderSide.SELL
        with pytest.raises(StrategyPositionError, match="net_other_owner_position"):
            await admit_strategy_entry(orders, order)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_pending_native_close_freezes_only_verified_opening_lots():
    service, context, repo, client, a, b = await setup()
    orders = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
    repo.create = AsyncMock(side_effect=lambda row: row)
    try:
        await service.evaluate_position(context)
        (market_close,) = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        submission = OrderSubmissionPayload.model_validate(market_close.as_payload()).to_submission()
        pending = await orders._create_pending_record(submission, "fixture-native-close", "FUT", "CME", "DAY", OPENED, "ib")
        assert pending.account == "DU1"
        assert pending.metrics_owner_id == "spec-deployment:6"
        assert pending.position_opened_at == OPENED
        assert pending.entry_order_links == [{"order_id":"1","quantity":1,"strategy_id":"spec-deployment:6",
                                              "opened_at":OPENED.isoformat()}]
        assert pending.raw_payload["metadata"]["performanceEntryLinks"] == pending.entry_order_links
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_session_exit_uses_only_policy_owners_native_quantity():
    from tests.risk_service.test_no_overnight_positions import record as session_record
    service, context, repo, client, a, b = await setup()
    a.risk_management_spec = session_record().risk_management_spec
    a.metadata["sessionWindows"] = [{"sessionOpen":(OPENED-timedelta(hours=1)).isoformat(),
        "sessionClose":(OPENED+timedelta(hours=1)).isoformat(), "symbol":"MNQ"}]
    async def positions(**kwargs):
        return await service._state_store.list_positions()
    service.refresh_positions_from_account = positions
    try:
        await service.enforce_no_overnight_positions(OPENED+timedelta(minutes=59))
        assert [(row.deployment_id, row.quantity) for row in client.submissions] == [(6,1)]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_reverse_signal_can_only_close_its_deployments_native_allocation():
    from tests.risk_service.test_strategy_signal_bridge import _MemoryRedis
    service, context, repo, client, a, b = await setup()
    a.exit_engine_spec.strategy_ee_spec.layers.state = runtime(6, reverse=True).exit_engine_spec.strategy_ee_spec.layers.state
    client.spec_exit_admission_capability = AsyncMock(return_value={"supported": True, "version": "v1"})
    service._redis_manager = _MemoryRedis()
    async def positions(**kwargs):
        return await service._state_store.list_positions()
    service.refresh_positions_from_account = positions
    end = OPENED+timedelta(minutes=10)
    payload = {"symbol":"MNQ", "workflowId":a.workflow_id,"strategyId":a.strategy_id,"specHash":a.spec_hash,
        "deploymentId":6, "contractId":815824267,"localSymbol":"MNQZ6", "marketTimestamp":end.isoformat(),
        "marketTimeframe":"5m", "isBarClose":True, "confirmedTimeframes":["5m"],
        "marketBar":{"symbol":"MNQ","open":100,"high":101,"low":99,"close":100,
                     "start":(end-timedelta(minutes=5)).isoformat(),"end":end.isoformat(),"is_closed":True,"timeframe":"5m"},
        "signals":[{"signalId":"reverse-owned-a","action":"SELL","timestamp":end.isoformat()}]}
    try:
        result = await service.evaluate_strategy_signals(payload)
        assert result["results"][0]["disposition"] == "consumed", result
        assert [(row.deployment_id,row.quantity) for row in client.submissions] == [(6,1)]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_opposite_entry_cannot_net_other_strategy_inventory_or_pending_entry(pending):
    service, context, repo, client, a, b = await setup()
    try:
        order = OrderRecord(id=10, symbol="MNQ", side=OrderSide.SELL, quantity=1, order_type=OrderType.MARKET,
            status=OrderStatus.PENDING_SUBMIT, adapter_id="ib", account="DU1", metrics_owner_id="spec-deployment:6",
            deployment_id=6, workflow_id=a.workflow_id, spec_hash=a.spec_hash, local_symbol="MNQZ6",
            contract_fingerprint="conid:815824267", position_effect="OPEN")
        foreign = OrderRecord(id=9, symbol="MNQ", side=OrderSide.BUY, quantity=2, order_type=OrderType.MARKET,
            status=OrderStatus.UNKNOWN, adapter_id="ib", account="DU1", metrics_owner_id="spec-deployment:44",
            local_symbol="MNQZ6", contract_fingerprint="conid:815824267")
        repo.list_close_admission_orders = AsyncMock(return_value=[foreign] if pending else [])
        orders = OrderExecutionService(repo, OrdersServiceSettings(), ib_client_factory=lambda: client.broker)
        reason = "pending_order" if pending else "net_other_owner_position"
        with pytest.raises(StrategyPositionError, match=reason):
            await admit_strategy_entry(orders, order)
        order.side = OrderSide.BUY
        await admit_strategy_entry(orders, order)  # Same-side independent ownership remains allowed.
    finally:
        await client.aclose()
