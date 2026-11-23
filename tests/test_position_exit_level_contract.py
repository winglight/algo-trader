import asyncio
import json

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.risk_api import RiskServiceClient
from src.position_exit_level_contract import PositionExitLevelUpdate


LIFECYCLE = "a" * 64
LEVEL = {"symbol": "MNQ", "contract_id": 59, "field": "sl", "price": 21550.25}


@pytest.mark.parametrize("quantity", [1, -1, 1.5, -1.5])
def test_explicit_current_manual_net_serializes_signed_quantity_without_lifecycle(quantity):
    body = {**LEVEL, "position_scope": "manual_net", "expected_position_quantity": quantity}
    dto = PositionExitLevelUpdate.model_validate(body)
    assert dto.model_dump(mode="json") == body
    assert "position_id" not in dto.model_dump(mode="json")


@pytest.mark.parametrize("selector", [
    {}, {"position_id": "arbitrary"},
    {"position_scope": "any", "expected_position_quantity": -1},
    {"expected_position_quantity": -1},
    {"position_scope": "manual_net"},
    {"position_scope": "manual_net", "expected_position_quantity": 0},
    {"position_scope": "manual_net", "expected_position_quantity": -0.0},
    {"position_scope": "manual_net", "expected_position_quantity": "1"},
    {"position_scope": "manual_net", "expected_position_quantity": True},
    {"position_scope": "manual_net", "expected_position_quantity": float("nan")},
    {"position_scope": "manual_net", "expected_position_quantity": float("inf")},
    {"position_scope": "manual_net", "expected_position_quantity": float("-inf")},
    {"position_id": LIFECYCLE, "position_scope": "manual_net", "expected_position_quantity": -1},
    {"position_id": LIFECYCLE, "position_scope": "manual_net"},
    {"position_id": LIFECYCLE, "expected_position_quantity": 1},
    {"position_id": LIFECYCLE, "expected_position_opened_at": "2026-11-23T01:02:03Z"},
])
def test_rejects_ambiguous_or_unsafe_selectors(selector):
    with pytest.raises(ValidationError):
        PositionExitLevelUpdate.model_validate({**LEVEL, **selector})


@pytest.mark.parametrize("selector", [
    {"position_id": LIFECYCLE},
    {"position_scope": "manual_net", "expected_position_quantity": -1},
])
def test_existing_sdk_client_sends_exact_gateway_to_risk_json(selector, monkeypatch):
    payload = {**LEVEL, **selector}
    model = PositionExitLevelUpdate.model_validate(payload)
    requests = []
    async def transport(self, method, path, *, params, json):
        # Last SDK transport boundary: check the actual serialization, not a
        # test reimplementation of the SDK's client method.
        requests.append((method, path, params, json))
        return {"saved": True}
    monkeypatch.setattr(RiskServiceClient, "_request", transport)
    client = RiskServiceClient("http://risk-fixture")
    assert asyncio.run(client.update_position_exit_level("logical-fixture", model)) == {"saved": True}
    assert requests == [("PUT", "/risk/exit/position-level", {"broker_account_id":"logical-fixture"}, payload)]
    assert PositionExitLevelUpdate.model_validate_json(json.dumps(requests[0][-1])) == model
