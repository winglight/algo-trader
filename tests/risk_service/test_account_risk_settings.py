from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.risk_service.routes import global_settings as routes


from src.risk_service.global_state import GlobalRiskCache
from tests.risk_service.test_account_identity_scope import Manager
import json


@pytest.fixture
def cache(monkeypatch):
    value = GlobalRiskCache(Manager())
    monkeypatch.setattr(routes, "_get_cache", lambda request: value)
    return value


@pytest.mark.asyncio
async def test_defaults_are_backend_owned_and_reading_does_not_change_another_account(cache):
    request = SimpleNamespace()
    await routes.update_global_settings(request, {"daily_max_loss": 500}, broker_account_id="A")
    response = await routes.get_global_settings(request, broker_account_id="B")
    assert response["settings"] == response["defaults"]
    assert response["settings"]["max_drawdown_ratio"] == .05
    assert response["defaultsVersion"] == "account-risk.v1"
    assert json.loads(cache._manager.client.values["risk:broker_account:settings:A"])["daily_max_loss"] == 500
    assert json.loads(cache._manager.client.values["risk:broker_account:settings:B"]) == response["defaults"]


@pytest.mark.asyncio
async def test_account_save_is_isolated_and_nullable_limits_can_be_cleared(cache):
    request = SimpleNamespace()
    await routes.update_global_settings(request, {"single_trade_max_loss": 100}, broker_account_id="A")
    await routes.update_global_settings(request, {"single_trade_max_loss": 250}, broker_account_id="B")
    response = await routes.update_global_settings(request, {"single_trade_max_loss": None}, broker_account_id="A")
    assert response["settings"]["single_trade_max_loss"] is None
    assert json.loads(cache._manager.client.values["risk:broker_account:settings:B"])["single_trade_max_loss"] == 250


@pytest.mark.asyncio
async def test_quantity_caps_default_empty_for_stored_policies_and_require_explicit_removal(cache):
    request = SimpleNamespace()
    response = await routes.get_global_settings(request, broker_account_id="A")
    legacy = {key: value for key, value in response["settings"].items() if key != "position_quantity_limits"}
    cache._manager.client.values["risk:broker_account:settings:A"] = json.dumps(legacy)
    assert (await routes.get_global_settings(request, broker_account_id="A"))["settings"]["position_quantity_limits"] == {}
    await routes.update_global_settings(request, {"position_quantity_limits": {"MNQ": 2}}, broker_account_id="A")
    response = await routes.update_global_settings(request, {"daily_max_loss": 500}, broker_account_id="A")
    assert response["settings"]["position_quantity_limits"] == {"MNQ": 2}
    response = await routes.update_global_settings(request, {"position_quantity_limits": {}}, broker_account_id="A")
    assert response["settings"]["position_quantity_limits"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"max_drawdown_ratio": float("nan")}, {"max_drawdown_ratio": 2},
    {"max_loss_streak_trades": 1.5}, {"halt_duration_days": 0},
    {"single_trade_max_loss": -1}, {"daily_max_loss": 0}, {"unknown": True},
    {"position_quantity_limits": {"MNQ": 0}}, {"position_quantity_limits": {"MNQ": True}},
    {"position_quantity_limits": {"MNQ": 1.5}}, {"position_quantity_limits": {"QQQ": "40"}},
    {"position_quantity_limits": {"MES": 1}},
])
async def test_invalid_values_are_rejected_without_reporting_success(cache, payload):
    with pytest.raises(HTTPException) as error:
        await routes.update_global_settings(SimpleNamespace(), payload, broker_account_id="A")
    assert error.value.status_code == 422
    assert not cache._manager.client.values
