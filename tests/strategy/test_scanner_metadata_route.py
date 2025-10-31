from typing import Any
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy.routes import include_routes


class _FakeScannerClient:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch_scanner_metadata(self) -> dict[str, Any]:
        self.calls += 1
        return {
            "instruments": ["FUT", "STK", "STK"],
            "locations": ["STK.US.MINOR", "STK.US.MAJOR"],
            "scanCodes": ["TOP_PERC_GAIN", "HOT_BY_VOLUME", "HOT_BY_VOLUME"],
            "filterDefinitions": [
                {
                    "key": "sector",
                    "label": " Sector ",
                    "type": "Enum",
                    "description": "Sector selection",
                    "options": [
                        {"value": "TECH", "label": " Technology "},
                        {"value": "FIN", "label": "Finance"},
                    ],
                },
                {
                    "key": "sector",
                    "label": "Duplicate should be ignored",
                },
                {
                    "key": "minVolume",
                    "label": " Minimum Volume",
                    "type": "NUMBER",
                    "defaultValue": 1500,
                    "min": 0,
                    "max": 100000,
                    "step": 500,
                    "required": True,
                    "options": [
                        {"label": "Ignored missing value"},
                        {"value": 1000},
                        {"value": object()},
                    ],
                },
                "invalid entry",
            ],
        }


def _create_app() -> tuple[TestClient, _FakeScannerClient]:
    app = FastAPI()
    include_routes(app)
    client = _FakeScannerClient()
    app.state.strategy_resources = SimpleNamespace(ib_scanner_client=client)
    return TestClient(app), client


def test_scanner_metadata_route_returns_sorted_unique() -> None:
    test_client, fake_client = _create_app()

    with test_client as http_client:
        response = http_client.get("/strategy/scanner/metadata")

    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "instruments": ["FUT", "STK"],
        "locations": ["STK.US.MAJOR", "STK.US.MINOR"],
        "scanCodes": ["HOT_BY_VOLUME", "TOP_PERC_GAIN"],
        "filterDefinitions": [
            {
                "key": "sector",
                "label": "Sector",
                "type": "enum",
                "description": "Sector selection",
                "options": [
                    {"label": "Technology", "value": "TECH"},
                    {"label": "Finance", "value": "FIN"},
                ],
            },
            {
                "key": "minVolume",
                "label": "Minimum Volume",
                "type": "number",
                "defaultValue": 1500,
                "min": 0,
                "max": 100000,
                "step": 500,
                "required": True,
                "options": [{"value": 1000}],
            },
        ],
    }
    assert fake_client.calls == 1


def test_scanner_metadata_route_handles_invalid_filter_payload() -> None:
    class _InvalidFilterClient(_FakeScannerClient):
        async def fetch_scanner_metadata(self) -> dict[str, object]:
            self.calls += 1
            return {
                "instruments": ["FUT"],
                "locations": ["GLOBEX"],
                "scanCodes": ["TOP_PERC_GAIN"],
                "filterDefinitions": "not-a-list",
            }

    app = FastAPI()
    include_routes(app)
    client = _InvalidFilterClient()
    app.state.strategy_resources = SimpleNamespace(ib_scanner_client=client)
    test_client = TestClient(app)

    with test_client as http_client:
        response = http_client.get("/strategy/scanner/metadata")

    assert response.status_code == 200
    payload = response.json()
    assert payload["filterDefinitions"]
    keys = {entry["key"] for entry in payload["filterDefinitions"]}
    assert "percentChangeAbove" in keys
    assert client.calls == 1


def test_scanner_metadata_route_without_client_returns_503() -> None:
    app = FastAPI()
    include_routes(app)
    test_client = TestClient(app)

    with test_client as http_client:
        response = http_client.get("/strategy/scanner/metadata")

    assert response.status_code == 503
    assert response.json()["detail"] == "Scanner client unavailable"
