import logging
from typing import Any, Mapping

import pytest

from src.strategy.orders_client import (
    OrdersClientError,
    OrdersClientUnavailable,
    OrderSubmissionRequest,
    StrategyOrderExecutor,
)


class _StubTelemetry:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def log_event(
        self,
        strategy_id: str,
        message: str,
        *,
        level: str = "INFO",
        tone: str = "neutral",
        details: Mapping[str, Any] | None = None,
        timestamp: Any | None = None,
    ) -> None:
        self.events.append(
            {
                "strategy_id": strategy_id,
                "message": message,
                "level": level,
                "tone": tone,
                "details": dict(details or {}),
                "timestamp": timestamp,
            }
        )


class _SuccessfulClient:
    def __init__(self) -> None:
        self.submissions: list[OrderSubmissionRequest] = []

    async def submit_order(self, submission: OrderSubmissionRequest) -> Mapping[str, Any]:
        self.submissions.append(submission)
        return {"id": "abc-123", "status": "submitted"}


class _FailingClient:
    def __init__(self, error: OrdersClientError | None = None) -> None:
        self.error = error or OrdersClientUnavailable("unavailable")
        self.submissions: list[OrderSubmissionRequest] = []

    async def submit_order(self, submission: OrderSubmissionRequest) -> Mapping[str, Any]:
        self.submissions.append(submission)
        raise self.error


class _StrategyStub:
    def __init__(self, name: str, telemetry: _StubTelemetry | None = None) -> None:
        self.name = name
        self.identifier: str | None = None
        self.description = name
        self.runtime_telemetry = telemetry
        self.logger = logging.getLogger(f"strategy.{name}")
        self.runtime_config = type("RuntimeConfig", (), {"name": name})()


@pytest.mark.asyncio
async def test_handle_orders_logs_successful_submission_telemetry() -> None:
    telemetry = _StubTelemetry()
    strategy = _StrategyStub("test-strategy", telemetry)
    client = _SuccessfulClient()
    executor = StrategyOrderExecutor(client)

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 10}

    await executor.handle_orders(strategy, [order])

    assert client.submissions, "expected order submission"
    matching = [event for event in telemetry.events if event["message"] == "strategy.order.submitted"]
    assert matching, "expected telemetry event for successful submission"
    event = matching[-1]
    assert event["tone"] == "positive"
    assert event["level"] == "INFO"
    assert event["details"].get("order")
    assert event["details"].get("response")


@pytest.mark.asyncio
async def test_handle_orders_logs_failed_submission_telemetry() -> None:
    telemetry = _StubTelemetry()
    strategy = _StrategyStub("test-strategy", telemetry)
    error = OrdersClientUnavailable("temporary outage")
    client = _FailingClient(error)
    executor = StrategyOrderExecutor(client)

    order = {"symbol": "AAPL", "side": "BUY", "quantity": 5}

    await executor.handle_orders(strategy, [order])

    assert client.submissions, "expected submission attempt"
    matching = [
        event for event in telemetry.events if event["message"] == "strategy.order.submit_failed"
    ]
    assert matching, "expected telemetry event for failed submission"
    event = matching[-1]
    assert event["tone"] == "warning"
    assert event["level"] == "WARN"
    details = event["details"]
    assert details.get("order")
    assert details.get("error") == str(error)


@pytest.mark.asyncio
async def test_handle_orders_logs_skipped_submission_reason() -> None:
    telemetry = _StubTelemetry()
    strategy = _StrategyStub("test-strategy", telemetry)
    client = _SuccessfulClient()
    executor = StrategyOrderExecutor(client)

    order = {"side": "BUY", "quantity": 2}

    await executor.handle_orders(strategy, [order])

    assert not client.submissions, "order without symbol should be skipped"
    matching = [
        event
        for event in telemetry.events
        if "Skipping order without symbol" in event["message"]
    ]
    assert matching, "expected telemetry event explaining skipped order"
    event = matching[-1]
    assert event["tone"] == "warning"
    assert event["level"] == "WARN"
    assert event["details"].get("order")
