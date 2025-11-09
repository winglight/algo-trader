import asyncio

import pytest
from fastapi import status

from tests.strategy.test_strategy_api import _create_app
from src.strategy_service.config import StrategyServiceSettings


@pytest.mark.integration
@pytest.mark.parametrize("auto_start", [True, False])
def test_update_scanner_profile_roundtrip_tag_filters(
    strategy_settings_factory, auto_start: bool
) -> None:
    settings: StrategyServiceSettings = strategy_settings_factory({"publish_status_events": False})
    client, resources, app = _create_app(settings)
    runner = app.state.strategy_runner

    try:
        with client:
            create_payload = {
                "strategy_type": "scanner_high_demand_low_supply",
                "title": "Tag Filter Scanner",
                "enabled": True,
                "parameters": {},
                "auto_start": auto_start,
                "ignore_schedule": True,
            }
            created = client.post("/strategies", json=create_payload)
            assert created.status_code == status.HTTP_201_CREATED
            strategy = created.json()["strategy"]
            strategy_id = strategy["id"]
            runtime_name = strategy["name"]

            profile_patch = {
                "instrument": "FUT",
                "location_code": "FUT.GLOBEX",
                "scan_code": "HOT_BY_VOLUME",
                "number_of_rows": 15,
                "filters": {"volumeAbove": 850_000},
                "tag_filters": {"sector": "TECH", "marketCapAbove": 1_250_000_000},
            }
            response = client.patch(
                f"/strategies/{strategy_id}/scanner/profile", json=profile_patch
            )
            assert response.status_code == status.HTTP_200_OK
            payload = response.json()
            assert payload["profile"]["filters"]["volumeAbove"] == 850_000
            assert payload["tag_filters"]["sector"] == "TECH"
            assert payload["tag_filters"]["marketCapAbove"] == 1_250_000_000

            detail = client.get(f"/strategies/{strategy_id}")
            assert detail.status_code == status.HTTP_200_OK
            config = detail.json()["config"]
            assert config["scanner_profile"]["instrument"] == "FUT"
            assert config["scanner_profile"]["filters"]["sector"] == "TECH"
            assert config["scanner_tag_filters"]["marketCapAbove"] == 1_250_000_000

            runtime_strategy = resources.manager.get(runtime_name)
            assert getattr(runtime_strategy, "scanner_spec").instrument == "FUT"
            assert getattr(runtime_strategy, "scanner_tag_filters")["sector"] == "TECH"
    finally:
        asyncio.run(runner.shutdown())
        asyncio.run(resources.metrics_scheduler.shutdown())
        asyncio.run(app.state.strategy_engine.dispose())
