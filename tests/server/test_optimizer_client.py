import httpx
import pytest
from pydantic import ValidationError

from server.optimizer import OptimizerMetadataResponse, OptimizerServiceClient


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
