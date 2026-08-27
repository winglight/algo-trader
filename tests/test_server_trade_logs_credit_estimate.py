from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.server.cloud_runtime_config import (
    CloudRuntimeConfigRepository,
    normalize_pnl_review_credit_estimate,
)
from src.server.routes import trade_logs


ESTIMATE = {
    "code": "pnl_review",
    "label": "Local trading report evaluation",
    "credits": 10,
    "minCredits": 8,
    "maxCredits": 15,
    "description": "Estimate",
    "source": "cloud_platform",
}


@pytest.mark.asyncio
async def test_credit_estimate_reads_only_local_config_repository() -> None:
    class Repository:
        async def load_pnl_review_credit_estimate(self) -> dict[str, object]:
            return dict(ESTIMATE)

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(cloud_runtime_config_repository=Repository())
        )
    )

    assert await trade_logs._fetch_pnl_review_credit_estimate(request) == ESTIMATE


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", [None, "raising"])
async def test_missing_local_credit_estimate_is_silent(repository: object) -> None:
    class RaisingRepository:
        async def load_pnl_review_credit_estimate(self) -> None:
            raise RuntimeError("database unavailable")

    value = RaisingRepository() if repository == "raising" else None
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(cloud_runtime_config_repository=value)
        )
    )

    assert await trade_logs._fetch_pnl_review_credit_estimate(request) is None


def test_invalid_cloud_credit_estimate_is_not_persistable() -> None:
    assert normalize_pnl_review_credit_estimate(None) is None
    assert normalize_pnl_review_credit_estimate({"credits": 0}) is None
    assert normalize_pnl_review_credit_estimate(
        {"credits": 10, "minCredits": 20, "maxCredits": 15}
    ) is None


@pytest.mark.asyncio
async def test_config_repository_round_trips_and_clears_credit_estimate() -> None:
    class MemoryRepository(CloudRuntimeConfigRepository):
        def __init__(self) -> None:
            self.value: str | None = None

        async def fetch_one(self, _sql: str, _parameters: object) -> dict[str, str] | None:
            return {"config_value": self.value} if self.value is not None else None

        async def execute(self, sql: str, parameters: tuple[object, ...]):
            if "INSERT INTO config" in sql:
                self.value = str(parameters[1])
                return SimpleNamespace(rowcount=1)
            if sql.startswith("DELETE"):
                self.value = None
                return SimpleNamespace(rowcount=1)
            raise AssertionError(sql)

    repository = MemoryRepository()
    await repository.save_pnl_review_credit_estimate(ESTIMATE)
    assert await repository.load_pnl_review_credit_estimate() == ESTIMATE

    await repository.save_pnl_review_credit_estimate(None)
    assert await repository.load_pnl_review_credit_estimate() is None


def test_api_compat_router_includes_trade_log_ai_routes() -> None:
    paths = {route.path for route in trade_logs.compat_router.routes}

    assert "/api/trade_logs/ai/credit-estimate" in paths
    assert "/api/trade_logs/ai/generate" in paths
