import httpx
import pytest
from pydantic import ValidationError

from server.optimizer import (
    OptimizerMetadataResponse,
    OptimizerParameterGroupsResponse,
    OptimizerPlanDataRangePayload,
    OptimizerServiceClient,
    OptimizerServiceResponseError,
)


@pytest.mark.anyio("asyncio")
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


@pytest.mark.anyio("asyncio")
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


@pytest.mark.anyio("asyncio")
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


@pytest.mark.anyio("asyncio")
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


@pytest.mark.anyio("asyncio")
async def test_optimizer_client_list_parameter_groups_validates_response() -> None:
    payload = {
        "groups": {
            "1h": [
                {
                    "planId": "plan-1",
                    "planName": "Plan Alpha",
                    "symbol": "ES",
                    "horizon": "1h",
                    "topBySharpe": {
                        "combinationIndex": 1,
                        "parameters": {"alpha": 0.1},
                        "sharpe": 1.2,
                        "totalReturn": 0.35,
                        "maxDrawdown": -0.05,
                        "horizonSharpeRatio": 1.15,
                    },
                    "metrics": {
                        "sharpeRatio": 1.2,
                        "totalReturn": 0.35,
                        "maxDrawdown": -0.05,
                        "score": 82.5,
                    },
                    "rankings": {
                        "sharpeRatio": 1,
                        "totalReturn": 2,
                        "maxDrawdown": 3,
                    },
                }
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/parameter-groups"
        return httpx.Response(200, json=payload)

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        response = await client.list_parameter_groups()
    finally:
        await client.aclose()

    assert isinstance(response, OptimizerParameterGroupsResponse)
    assert "1h" in response.groups
    entry = response.groups["1h"][0]
    assert entry.plan_id == "plan-1"
    assert entry.metrics.sharpe_ratio == pytest.approx(1.2)
    assert entry.rankings.max_drawdown == 3


@pytest.mark.anyio("asyncio")
async def test_optimizer_client_list_parameter_groups_invalid_payload_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/parameter-groups"
        return httpx.Response(200, json={"groups": ["invalid"]})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(ValidationError):
            await client.list_parameter_groups()
    finally:
        await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_optimizer_client_delete_job_returns_boolean() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/optimizer/tasks/job-1"
        return httpx.Response(200, json={"deleted": True, "status": "deleted"})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        deleted = await client.delete_job("job-1")
    finally:
        await client.aclose()

    assert deleted is True


@pytest.mark.anyio("asyncio")
async def test_optimizer_client_delete_job_invalid_payload_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"deleted": "maybe"})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )

    try:
        with pytest.raises(OptimizerServiceResponseError):
            await client.delete_job("job-2")
    finally:
        await client.aclose()
