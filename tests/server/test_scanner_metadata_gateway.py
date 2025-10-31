from __future__ import annotations

from contextlib import contextmanager
from typing import Iterable, Iterator

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.server.routes import strategy as strategy_routes
from src.server.strategy import (
    ScannerMetadataResponse,
    StrategyServiceResponseError,
    StrategyServiceUnavailable,
)


class _SequencedStrategyClient:
    def __init__(self, responses: Iterable[object]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def get_scanner_metadata(self) -> ScannerMetadataResponse:
        index = self.calls
        self.calls += 1
        if index >= len(self._responses):
            raise RuntimeError("No more responses configured")
        result = self._responses[index]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, ScannerMetadataResponse):
            return result
        raise TypeError("Unexpected response type")


def _create_app(strategy_client: object) -> FastAPI:
    app = FastAPI()
    app.include_router(strategy_routes.router)
    app.dependency_overrides[strategy_routes.get_current_user] = lambda: object()
    app.state.strategy_client = strategy_client
    setattr(app.state, strategy_routes._SCANNER_METADATA_CACHE_ATTR, None)
    return app


@contextmanager
def _test_client_for(responses: Iterable[object]) -> Iterator[tuple[TestClient, _SequencedStrategyClient]]:
    client = _SequencedStrategyClient(responses)
    app = _create_app(client)
    with TestClient(app) as test_client:
        yield test_client, client


def test_scanner_metadata_caches_successful_payload() -> None:
    payload = ScannerMetadataResponse(
        instruments=["STK"],
        locations=["STK.US.MAJOR"],
        scanCodes=["TOP_PERC_GAIN"],
        filterDefinitions=[
            {
                "key": "marketCap",
                "label": "Market Cap",
                "type": "double",
                "description": "Minimum market capitalisation",
                "min": 0.0,
                "max": 1000000000.0,
            }
        ],
    )
    with _test_client_for([payload]) as (http_client, _):
        response_first = http_client.get("/strategy/scanner/metadata")
        response_second = http_client.get("/strategy/scanner/metadata")

    assert response_first.status_code == 200
    assert response_first.json() == payload.model_dump(by_alias=True)
    assert response_second.status_code == 200
    assert response_second.json() == payload.model_dump(by_alias=True)


def test_scanner_metadata_returns_cached_on_service_unavailable() -> None:
    payload = ScannerMetadataResponse(
        instruments=["FUT"],
        locations=["FUT.GLOBEX"],
        scanCodes=["HOT_BY_VOLUME"],
        filterDefinitions=[
            {
                "key": "sector",
                "label": "Sector",
                "type": "enum",
                "options": [
                    {"value": "TECH", "label": "Technology"},
                    {"value": "FIN", "label": "Finance"},
                ],
            }
        ],
    )
    responses = [payload, StrategyServiceUnavailable("service down")]
    with _test_client_for(responses) as (http_client, _):
        response_first = http_client.get("/strategy/scanner/metadata")
        response_second = http_client.get("/strategy/scanner/metadata")

    assert response_first.status_code == 200
    assert response_first.json() == payload.model_dump(by_alias=True)
    assert response_second.status_code == 200
    assert response_second.json() == payload.model_dump(by_alias=True)


def test_scanner_metadata_returns_fallback_when_service_unavailable_initially() -> None:
    responses: list[object] = [StrategyServiceUnavailable("offline")]
    with _test_client_for(responses) as (http_client, strategy_client):
        response = http_client.get("/strategy/scanner/metadata")

    assert response.status_code == 200
    assert response.json() == strategy_routes._SCANNER_METADATA_FALLBACK.model_dump()
    assert strategy_client.calls == 1


def test_scanner_metadata_returns_fallback_and_uses_cache_on_timeout() -> None:
    timeout_error = StrategyServiceUnavailable("timeout")
    with _test_client_for([timeout_error]) as (http_client, strategy_client):
        response_first = http_client.get("/strategy/scanner/metadata")
        response_second = http_client.get("/strategy/scanner/metadata")

    assert response_first.status_code == 200
    assert response_first.json() == strategy_routes._SCANNER_METADATA_FALLBACK.model_dump()
    assert response_second.status_code == 200
    assert response_second.json() == strategy_routes._SCANNER_METADATA_FALLBACK.model_dump()
    assert strategy_client.calls == 1


def test_scanner_metadata_returns_fallback_on_server_error() -> None:
    error = StrategyServiceResponseError(status_code=502, detail="bad gateway")
    with _test_client_for([error]) as (http_client, _):
        response = http_client.get("/strategy/scanner/metadata")

    assert response.status_code == 200
    assert response.json() == strategy_routes._SCANNER_METADATA_FALLBACK.model_dump()


def test_scanner_metadata_fallback_includes_percent_change_filters() -> None:
    fallback = strategy_routes._SCANNER_METADATA_FALLBACK.model_dump()
    filter_definitions = fallback.get("filterDefinitions") or []
    keys = {entry.get("key") for entry in filter_definitions if isinstance(entry, dict)}
    assert {"percentChangeAbove", "floatSharesBelow", "changePercAbove", "changePercBelow"}.issubset(keys)
