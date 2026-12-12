"""Automated Copilot entries consume the existing market-price topic."""
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.strategy_spec_service import copilot_conditional, copilot_current_price
from src.strategy_spec_service.copilot_current_price import CurrentPriceMonitor
from tests.strategy_spec_service.test_copilot_conditional_api import Repository


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "wrong", "trigger", "stop", "target"), [
    ("buy", 26315.75, 26316, 26300, 26350),
    ("sell", 26316.25, 26316, 26394.25, 26156.50),
    ("sell", 26316.25, 26150, 26394.25, 26156.50),
])
async def test_price_push_releases_once_after_a_gap(side, wrong, trigger, stop, target, monkeypatch):
    now = datetime(2026, 12, 11, 20, 50, 16, tzinfo=UTC)
    monkeypatch.setattr(copilot_conditional, "_now", lambda: now)
    repository = Repository()
    order_client = SimpleNamespace(submit_order_intent=AsyncMock())
    risk_client = SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)))
    authorization = AsyncMock()
    service = SimpleNamespace(repository=repository, _copilot_conditional_rollout=True,
        _orders_client=order_client, _risk_client=risk_client,
        copilot_automation=SimpleNamespace(authorize_entry=authorization))
    monitor = service.copilot_current_prices = CurrentPriceMonitor(
        lambda: now, partial(copilot_conditional.consume_current_price, service), Mock(),
    )
    account = {"nativeAccount": "fixture"}
    receipt = dict(executionMode="conditional", status="waiting_review", reason=None, revision=2,
        operationId="price-plan", armedAt=now.timestamp(), expiresAt=(now+timedelta(minutes=10)).timestamp(),
        dispatchMode="standard", reviewAt=(now+timedelta(minutes=10)).timestamp(), brokerSubmitted=False,
        _provenance=dict(automation={"taskId":"fixture"}, executionAccount=account), conditionalPlan=dict(
            symbol="MNQ", side=side, timeframe="5m", trigger="close_break_retest", breakoutPrice="26316",
            entryPriceBoundary="26315.50", stopLossPrice=str(stop), takeProfitPrice=str(target), quantity=1,
            contract={"id":815824267, "localSymbol":"MNQZ6"}, priceEvidence="touch_review_market"))
    repository.db.execute("INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("price-plan", "owner", "turn", "plan", "", "{}", receipt["armedAt"], receipt["expiresAt"], None,
         "conditional", json.dumps(receipt), receipt["armedAt"]))
    async def submit(intent):
        assert intent["orderType"] == "market" and intent["limitPrice"] is None
        assert intent["contractId"] == 815824267 and intent["side"] == side
        assert intent["metadata"]["copilotExecutionDeadline"] == receipt["expiresAt"]
        row = await copilot_conditional.read_row(repository, "price-plan")
        assert row["state"] == "pending"
        return SimpleNamespace(order=dict(id=1, command_id=intent["intentId"], metrics_owner_id=intent["intentId"],
            status="Submitted", order_type="MKT", side=side.upper(), symbol="MNQ", quantity=1,
            position_effect="OPEN", contract_fingerprint="conid:815824267", adapter_order_id="fixture"))
    order_client.submit_order_intent.side_effect = submit

    try:
        await copilot_conditional.restore_automated_entries(service)
        row = await copilot_conditional.read_row(repository, "price-plan")
        updated = json.loads(row["receipt_json"])
        assert updated["status"] == "waiting_price" and "reviewAt" not in updated
        assert updated["expiresAt"] == receipt["expiresAt"]

        def payload(price, **overrides):
            return dict(dict(symbol="MNQ", contract_id=815824267, sec_type="FUT", local_symbol="MNQZ6",
                status="ok", delivery_kind="PUSH", timestamp=now.isoformat(), observed_at=now.isoformat(),
                price_source="bar_close_5s", price=price), **overrides)

        async def messages(_channel):
            yield payload(wrong)
            yield payload(trigger, contract_id=99, local_symbol="MNQH7")
            yield payload(trigger, delivery_kind="READ")
            yield payload(trigger, heartbeat=True)
            yield payload(trigger, timestamp=(now-timedelta(seconds=30)).isoformat())
            order_client.submit_order_intent.assert_not_awaited()
            now_at_gap = now + timedelta(minutes=1)
            yield payload(trigger, timestamp=now_at_gap.isoformat())  # Timestamp ahead of the current clock.
            order_client.submit_order_intent.assert_not_awaited()
            advance_clock()
            yield payload(trigger)
            yield payload(trigger)
            await asyncio.gather(*tuple(monitor.inflight.values()))
            yield payload(trigger)
            raise asyncio.CancelledError

        def advance_clock():
            nonlocal now
            now += timedelta(minutes=1)

        listener = AsyncMock(side_effect=messages)
        monkeypatch.setattr(copilot_current_price, "resolve_market_data_channels", lambda: {
            "MARKET_DATA_REDIS_CHANNEL_PREFIX": "ati.", "MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL": "market.price.latest",
        })
        monkeypatch.setattr(copilot_current_price, "PubSubChannel", lambda _: SimpleNamespace(listen=listener))
        with pytest.raises(asyncio.CancelledError):
            await monitor.listen(None)
        listener.assert_awaited_once_with("ati.market.price.latest-*")
        order_client.submit_order_intent.assert_awaited_once()
        authorization.assert_awaited_once()
        row = await copilot_conditional.read_row(repository, "price-plan")
        result = json.loads(row["receipt_json"])
        assert result["status"] == "submitted"
        assert result["releasePriceSource"] == "market_data_latest_price"
        assert Decimal(result["observedMarketPrice"]) == Decimal(trigger)
    finally:
        await monitor.close()
        repository.db.close()
