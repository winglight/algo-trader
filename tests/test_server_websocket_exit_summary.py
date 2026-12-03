from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import datetime

import httpx
import pytest

from src.server.risk import ExitSummaryResponse, RiskServiceClient, RiskServiceUnavailable
from src.server.routes.websocket import (
    _compact_exit_summary_payload,
    _push_exit_summary_snapshot,
)


def _risk_snapshot() -> dict:
    return {
        "items": [{
            "symbol": "MNQ",
            "settings": {"active_rule_id": "spec-ee:trend:strategy_ee", "enabled": True},
            "runtime": {
                "local_symbol": "MNQZ6",
                "contract_id": 815824267,
                "atr_value": 20.142857142857142,
                "stop_loss_price": 31032.5,
                "take_profit_price": 31184.644285714283,
                "strategy_positions": [{
                    "position_id": "short-position",
                    "position_qty": -40,
                    "avg_cost": 655.45,
                    "stop_loss_price": 657.45,
                    "take_profit_price": 651.45,
                }],
                "ownership_status": "verified",
            },
            "stats": {},
        }],
        "timestamp": "2026-10-01T05:45:00+00:00",
    }


def test_exit_subscription_snapshot_matches_mapping_and_typed_response() -> None:
    payload = _risk_snapshot()
    typed = ExitSummaryResponse.model_validate(payload)
    assert _compact_exit_summary_payload(typed) == _compact_exit_summary_payload(payload)


@pytest.mark.asyncio
async def test_initial_subscription_and_reconnect_preserve_exit_values() -> None:
    snapshot = _risk_snapshot()

    def risk_response(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/risk/exit/summary"
        return httpx.Response(200, json=snapshot)

    client = RiskServiceClient(
        base_url="http://risk.test", transport=httpx.MockTransport(risk_response),
    )
    hub = SimpleNamespace(send_direct=AsyncMock())
    app = SimpleNamespace(state=SimpleNamespace(risk_client=client))
    try:
        for client_id in ("initial-client", "reconnected-client"):
            await _push_exit_summary_snapshot(app, hub, client_id)
            sent_id, envelope = hub.send_direct.call_args.args
            assert sent_id == client_id
            assert envelope["event"] == "risk.exit.summary"
            item = envelope["payload"]["items"][0]
            assert item["symbol"] == "MNQ"
            for field, value in snapshot["items"][0]["runtime"].items():
                assert item["runtime"][field] == value
    finally:
        await client.aclose()


def test_empty_authoritative_snapshot_remains_empty() -> None:
    assert _compact_exit_summary_payload(ExitSummaryResponse(items=[]))["items"] == []


@pytest.mark.asyncio
async def test_exit_summary_recovers_on_the_same_subscription(monkeypatch) -> None:
    from src.server.routes import websocket

    sleep = AsyncMock()
    monkeypatch.setattr(websocket.asyncio, "sleep", sleep)
    read_summary = AsyncMock(side_effect=[
        RiskServiceUnavailable("Risk service is not ready"),
        RiskServiceUnavailable("Risk service is not ready"),
        ExitSummaryResponse.model_validate(_risk_snapshot()),
    ])
    app = SimpleNamespace(state=SimpleNamespace(risk_client=SimpleNamespace(exit_summary=read_summary)))
    hub = SimpleNamespace(send_direct=AsyncMock())
    await _push_exit_summary_snapshot(app, hub, "original-client")

    assert [call.args for call in sleep.await_args_list] == [(1,), (2,)]
    failure, success = [call.args for call in hub.send_direct.await_args_list]
    assert failure[0] == success[0] == "original-client"
    assert failure[1]["code"] == "risk_exit_summary_unavailable"
    assert datetime.fromisoformat(failure[1]["timestamp"]).tzinfo is not None
    assert "payload" not in failure[1]
    assert success[1]["event"] == "risk.exit.summary"
    assert success[1]["payload"]["items"][0]["symbol"] == "MNQ"
