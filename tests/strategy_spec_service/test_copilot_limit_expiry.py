"""Exercise the durable Copilot limit deadline through the existing order port."""
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.copilot_conditional import read_row
from src.strategy_spec_service.copilot_limit_expiry import EXPIRED_LIMIT, expire_automated_limits
from src.strategy_spec_service.copilot_order_protection import build
from tests.strategy_spec_service.test_copilot_conditional_api import Repository


DEADLINE = datetime(2026, 12, 11, 21, tzinfo=UTC)
OPERATION = "limit-plan"


@pytest.fixture
def repository():
    repo = Repository()
    yield repo
    repo.db.close()


def seed(repository, *, state="started", kind="limit", trigger="close_break", automated=True):
    plan = dict(symbol="MNQ", side="buy", trigger=trigger, timeframe="5m", quantity=2,
                entryPrice="26316", stopLossPrice="26250", takeProfitPrice="26500",
                takeProfitPrices=["26500"], contract=dict(id=815824267, localSymbol="MNQZ6"))
    binding = dict(environment="PAPER", profileId="fixture")
    provenance = {"executionAccount": binding, "turnId": "fixture"}
    if automated:
        provenance["automation"] = {"taskId": "fixture"}
    value = build(plan, OPERATION, provenance)
    intent = dict(orderType=kind, intentId="copilot-plan:"+OPERATION, side="buy", symbol="MNQ", quantity=2,
                  metadata={"entrySignal": {"referenceLevels": {"copilotStop": 26250, "copilotTarget": 26500}}})
    prepared = dict(intent=intent, orderType=kind, marketPrice=26320, entryPrice=26316)
    receipt = dict(operationId=OPERATION, executionMode="conditional", dispatchMode="standard",
                   expiresAt=DEADLINE.timestamp(), status="submitted" if state == "started" else "outcome_unknown",
                   conditionalPlan=plan, orderProtection=value, _provenance=provenance, _preparedNative=prepared,
                   revision=3, brokerSubmitted=state == "started", _username="fixture")
    armed = (DEADLINE - timedelta(minutes=30)).timestamp()
    repository.db.execute("INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (OPERATION, "owner", "turn", "plan", "", "{}", armed, receipt["expiresAt"], None, state,
         json.dumps(receipt), armed))
    return receipt, binding


def native(status, filled=0, **extra):
    return dict(dict(id=81, command_id="copilot-plan:"+OPERATION, metrics_owner_id="copilot-plan:"+OPERATION,
        contract_fingerprint="conid:815824267", symbol="MNQ", side="BUY", order_type="LMT",
        position_effect="OPEN", quantity=2, filled_quantity=filled, status=status, adapter_order_id="sim"), **extra)


def service_for(repository, binding, order, **orders):
    return SimpleNamespace(repository=repository,
        copilot_automation=SimpleNamespace(account=AsyncMock(return_value=binding)),
        _orders_client=SimpleNamespace(list_orders=AsyncMock(return_value=SimpleNamespace(items=[order])),
                                       cancel_order=AsyncMock(**orders)), _event_publisher=SimpleNamespace(publish=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "filled", "journal_state"), [
    ("Submitted", 0, "started"), ("PartiallyFilled", 1, "started"), ("Submitted", 0, "pending"),
])
async def test_limit_expiry_cancels_only_the_outstanding_order(repository, status, filled, journal_state):
    receipt, binding = seed(repository, state=journal_state)
    order = native(status, filled)
    # A new service process only needs the persisted journal and native order.
    service = service_for(repository, binding, order, return_value=native("Cancelled", filled))
    await expire_automated_limits(service, DEADLINE - timedelta(milliseconds=1))
    service._orders_client.list_orders.assert_not_awaited()

    await expire_automated_limits(service, DEADLINE)
    await expire_automated_limits(service, DEADLINE + timedelta(seconds=10))

    service._orders_client.cancel_order.assert_awaited_once_with(81, reason=EXPIRED_LIMIT)
    service._orders_client.list_orders.assert_awaited_once()
    service._event_publisher.publish.assert_awaited_once()
    row = await read_row(repository, OPERATION)
    result = json.loads(row["receipt_json"])
    assert row["state"] == "started" and result["status"] == "cancelled"
    assert result["reason"] == EXPIRED_LIMIT and result["order"]["filled_quantity"] == filled
    assert result["orderProtection"] == receipt["orderProtection"]


@pytest.mark.asyncio
async def test_cancel_retry_leaves_a_concurrent_fill_authoritative(repository):
    _, binding = seed(repository)
    order = native("Submitted")
    service = service_for(repository, binding, order, side_effect=[TimeoutError(), native("Filled", 2)])
    await expire_automated_limits(service, DEADLINE)
    row = await read_row(repository, OPERATION)
    assert json.loads(row["receipt_json"])["status"] == "submitted"

    await expire_automated_limits(service, DEADLINE + timedelta(seconds=5))
    await expire_automated_limits(service, DEADLINE + timedelta(seconds=10))
    row = await read_row(repository, OPERATION)
    result = json.loads(row["receipt_json"])
    assert service._orders_client.cancel_order.await_count == 2
    assert result["status"] == "submitted" and result["orderOutcome"] == "Filled"
    assert result["order"]["filled_quantity"] == 2


@pytest.mark.asyncio
async def test_waits_for_cancel_acknowledgement_and_respects_the_bound_account(repository):
    _, binding = seed(repository)
    service = service_for(repository, dict(binding, environment="LIVE"), native("Submitted"))
    await expire_automated_limits(service, DEADLINE)
    service._orders_client.cancel_order.assert_not_awaited()

    service.copilot_automation.account.return_value = binding
    service._orders_client.list_orders.return_value = SimpleNamespace(items=[native("PendingCancel", 1)])
    await expire_automated_limits(service, DEADLINE + timedelta(seconds=5))
    service._orders_client.cancel_order.assert_not_awaited()

    service._orders_client.list_orders.return_value = SimpleNamespace(items=[
        native("Cancelled", 1, rejection_reason=EXPIRED_LIMIT),
    ])
    await expire_automated_limits(service, DEADLINE + timedelta(seconds=10))
    result = json.loads((await read_row(repository, OPERATION))["receipt_json"])
    assert result["reason"] == EXPIRED_LIMIT and result["order"]["filled_quantity"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"kind": "market"}, {"trigger": "immediate"}, {"automated": False}])
async def test_expiry_is_limited_to_automated_conditional_limit_orders(repository, changes):
    _, binding = seed(repository, **changes)
    service = service_for(repository, binding, native("Submitted"))
    await expire_automated_limits(service, DEADLINE)
    service._orders_client.list_orders.assert_not_awaited()
