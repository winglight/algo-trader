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
@pytest.mark.parametrize(("side", "quote", "kind", "entry", "stop", "target", "fill",
                          "filled_stop", "cooling", "trail_stop", "trigger", "max_points", "blocked"), [
    ("buy", 26315.75, "market", 26316, 26300, 26350, None, None, False, None, "close_break", None, False),
    ("buy", 26316, "market", 26316, 26300, 26350, None, None, False, None, "close_break", None, False),
    ("buy", 26316.25, "limit", 26316, 26300, 26350, 26315.50, 26299.50, False, None, "close_break", None, False),
    ("sell", 26316.25, "market", 26316, 26394.25, 26156.50, 26321.50, 26399.75, False, True, "close_break", None, False),
    ("sell", 26316, "market", 26316, 26394.25, 26156.50, None, None, False, None, "close_break", None, False),
    ("sell", 26315.75, "limit", 26316, 26394.25, 26156.50, None, None, False, None, "close_break", None, False),
    ("buy", 26368.75, "market", 26402.50, 26337.25, 26536, 26370.50, 26305.25, False, False, "close_break_retest", 65.25, False),
    ("buy", 26368.75, "market", 26402.50, 26337.25, 26536, 26370.50, 26305.25, False, True, "close_break", 65.25, False),
    ("buy", 26368.875, "market", 26402.50, 26337.25, 26536, None, None, False, True, "close_break", 65.25, True),
    ("buy", 26316, "limit", 26316, 26300, 26350, 26315.50, 26299.50, False, True, "immediate", 16, False),
    ("buy", 26316, "limit", 26316, 26300, 26350, None, None, False, False, "immediate", 15.75, True),
    ("sell", 26316, "market", 26316, 26394.25, 26156.50, None, None, True, None, "close_break", None, False),
    ("sell", 26258.25, "market", 26233.50, 26393.50, 25910.50, None, None, False, True, "close_break", None, True),
    ("sell", 26258.25, "market", 26233.50, 26393.50, 25910.50, None, None, False, True, "close_break", 160, False),
])
async def test_price_push_chooses_order_once_after_a_gap(side, quote, kind, entry, stop, target,
                                                        fill, filled_stop, cooling, trail_stop, trigger,
                                                        max_points, blocked, monkeypatch):
    now = datetime(2026, 12, 11, 20, 50, 16, tzinfo=UTC)
    monkeypatch.setattr(copilot_conditional, "_now", lambda: now)
    repository = Repository()
    order_client = SimpleNamespace(submit_order_intent=AsyncMock())
    risk_client = SimpleNamespace(evaluate_order=AsyncMock(return_value=SimpleNamespace(permitted=True)))
    authorization = AsyncMock()
    cooldown_until = now.timestamp() + 120
    if cooling:
        error = copilot_conditional.reject("COPILOT_AUTOMATION_ENTRY_COOLDOWN")
        error.detail["cooldownUntil"] = cooldown_until
        authorization.side_effect = error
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
            symbol="MNQ", side=side, timeframe="5m", trigger=trigger, breakoutPrice=str(entry),
            entryPriceBoundary=str(entry), stopLossPrice=str(stop), takeProfitPrice=str(target), quantity=1,
            contract={"id":815824267, "localSymbol":"MNQZ6"}, priceEvidence="touch_review_market"))
    if trail_stop is not None:
        receipt["conditionalPlan"]["trailStop"] = trail_stop
    if max_points is not None:
        receipt["conditionalPlan"]["maxInitialStopPoints"] = max_points
    repository.db.execute("INSERT INTO strategy_copilot_plan_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("price-plan", "owner", "turn", "plan", "", "{}", receipt["armedAt"], receipt["expiresAt"], None,
         "conditional", json.dumps(receipt), receipt["armedAt"]))
    async def submit(intent):
        expected_entry = entry if kind == "limit" else quote
        expected_stop = expected_entry + stop - entry
        assert intent["orderType"] == kind
        assert intent["limitPrice"] == (entry if kind == "limit" else None)
        assert intent["contractId"] == 815824267 and intent["side"] == side
        assert intent["metadata"]["entrySignal"]["entryPrice"] == expected_entry
        expected_target = expected_entry + target - entry if trail_stop else target
        assert intent["metadata"]["entrySignal"]["referenceLevels"] == {
            "copilotStop": expected_stop, "copilotTarget": expected_target,
        }
        assert risk_client.evaluate_order.await_args.args[0].stop_price == expected_stop
        assert intent["metadata"]["copilotExecutionDeadline"] == receipt["expiresAt"]
        row = await copilot_conditional.read_row(repository, "price-plan")
        assert row["state"] == "pending"
        metadata = json.loads(row["receipt_json"])["orderProtection"]["metadata"]
        durable = metadata["fillProtection"]
        assert Decimal(durable["riskDistance"]) == Decimal(abs(entry - stop))
        if trail_stop:
            assert metadata["trailingPoints"] == {"copilotStop": abs(entry - stop), "copilotTarget": abs(entry - target)}
            assert Decimal(durable["targetDistance"]) == Decimal(abs(entry - target))
        else:
            assert "trailingPoints" not in metadata
        return SimpleNamespace(order=dict(id=1, command_id=intent["intentId"], metrics_owner_id=intent["intentId"],
            status="Submitted" if fill is None else "Filled", avg_fill_price=fill, filled_quantity=int(fill is not None),
            order_type="LMT" if kind == "limit" else "MKT", side=side.upper(), symbol="MNQ", quantity=1,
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
                price_source="last", price=price), **overrides)

        buy = side == "buy"
        breakout = trigger != "immediate"
        confirming_quote = entry + (0.25 if buy else -0.25) if breakout else quote

        async def messages(_channel):
            yield payload(confirming_quote, contract_id=99, local_symbol="MNQH7")
            yield payload(confirming_quote, delivery_kind="READ")
            yield payload(confirming_quote, heartbeat=True)
            yield payload(confirming_quote, timestamp=(now-timedelta(seconds=30)).isoformat())
            yield payload(confirming_quote, timestamp=(now-timedelta(seconds=1)).isoformat())  # Before arming.
            order_client.submit_order_intent.assert_not_awaited()
            now_at_gap = now + timedelta(minutes=1)
            yield payload(confirming_quote, timestamp=now_at_gap.isoformat())  # Timestamp ahead of the current clock.
            order_client.submit_order_intent.assert_not_awaited()
            advance_clock()
            if breakout:
                premature = entry + (-0.25 if buy else 0.25)
                yield payload(premature)
                yield payload(entry)
                assert not monitor.inflight
                # The repository consumer independently guards the trigger too.
                await copilot_conditional.consume_current_price(service, "price-plan", ("MNQ", 815824267, "MNQZ6"),
                    copilot_current_price.CurrentPrice(now, Decimal(str(premature))))
                risk_client.evaluate_order.assert_not_awaited()
            yield payload(confirming_quote)
            # A newer quote can improve the order type only after confirmation.
            yield payload(quote)
            await asyncio.gather(*tuple(monitor.inflight.values()))
            yield payload(confirming_quote)  # No duplicate order after later ticks.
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
        row = await copilot_conditional.read_row(repository, "price-plan")
        result = json.loads(row["receipt_json"])
        if blocked:
            risk_client.evaluate_order.assert_not_awaited()
            authorization.assert_not_awaited()
            order_client.submit_order_intent.assert_not_awaited()
            assert row["state"] == "conditional" and result["status"] == "invalidated"
            assert result["reason"] == "COPILOT_AUTOMATION_INITIAL_STOP_TOO_WIDE"
            return
        authorization.assert_awaited_once()
        if cooling:
            order_client.submit_order_intent.assert_not_awaited()
            assert row["state"] == "conditional" and result["status"] == "invalidated"
            assert result["reason"] == "COPILOT_AUTOMATION_ENTRY_COOLDOWN"
            assert result["cooldownUntil"] == cooldown_until
            assert not repository.locks
            return
        order_client.submit_order_intent.assert_awaited_once()
        assert result["status"] == "submitted"
        assert result["releasePriceSource"] == "market_data_latest_price"
        assert result["orderType"] == kind
        assert Decimal(result["observedMarketPrice"]) == Decimal(quote)
        if breakout:
            assert Decimal(result["breakoutConfirmedPrice"]) == Decimal(confirming_quote)
            assert Decimal(result["conditionalPlan"]["breakoutPrice"]) == Decimal(entry)
        assert result.get("eeMode") == ("trail_stop" if trail_stop else None)
        if fill is not None:
            assert Decimal(result["entryPrice"]) == Decimal(fill)
            assert Decimal(result["confirmedStopLossPrice"]) == Decimal(filled_stop)
            filled_target = fill + target - entry if trail_stop else target
            assert [Decimal(value) for value in result["confirmedTakeProfitPrices"]] == [Decimal(filled_target)]
    finally:
        await monitor.close()
        repository.db.close()
