import httpx
import pytest
from pydantic import ValidationError

from server.optimizer import (
    OptimizerMetadataResponse,
    OptimizerPlanDataRangePayload,
    OptimizerServiceClient,
    OptimizerServiceResponseError,
)


@pytest.mark.anyio
async def test_optimizer_client_get_metadata_validates_response() -> None:
    payload = {
        "base_metrics": ["sharpe"],
        "feature_metrics": ["drawdown"],
        "algorithms": ["grid"],
        "defaults": {"algorithm": "grid"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/metadata"
        return httpx.Response(200, json=payload)

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        metadata = await client.get_metadata()
    finally:
        await client.aclose()

    assert isinstance(metadata, OptimizerMetadataResponse)
    assert metadata.base_metrics == ["sharpe"]
    assert metadata.defaults == {"algorithm": "grid"}


@pytest.mark.anyio
async def test_optimizer_client_get_metadata_invalid_payload_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"algorithms": "invalid"})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(ValidationError):
            await client.get_metadata()
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_optimizer_client_get_plan_data_range_returns_bounds() -> None:
    payload = {"start_date": "2024-05-20", "end_date": "2024-05-21"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/plans/data-range"
        assert request.url.params["symbol"] == "ES"
        return httpx.Response(200, json=payload)

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        response = await client.get_plan_data_range("ES")
    finally:
        await client.aclose()

    assert isinstance(response, OptimizerPlanDataRangePayload)
    assert response.start_date == "2024-05-20"
    assert response.end_date == "2024-05-21"


@pytest.mark.anyio
async def test_optimizer_client_get_plan_data_range_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/plans/data-range"
        return httpx.Response(404, json={"detail": "symbol not found"})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(OptimizerServiceResponseError) as excinfo:
            await client.get_plan_data_range("NQ")
    finally:
        await client.aclose()

    assert excinfo.value.status_code == 404
