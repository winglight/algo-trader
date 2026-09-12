from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.schemas import (
    StrategySpecDeploymentCreateRequest,
    StrategySpecDeploymentSummary,
    StrategySpecScreenerDeploymentRequest,
)
from src.strategy_spec_service.service import StrategySpecService


def request(**overrides):
    payload = {
        "packageId": 7,
        "versionId": 9,
        "deploymentTemplateId": "paper-default",
        "symbol": "TEST",
        "eventId": "event-1",
        "screenerId": "small-cap-hod",
        "definitionRevision": 3,
        "actor": "admin",
        "mode": "AUTO_PAPER",
        "paperOnly": True,
    }
    payload.update(overrides)
    return StrategySpecScreenerDeploymentRequest.model_validate(payload)


def deployment() -> StrategySpecDeploymentSummary:
    return StrategySpecDeploymentSummary.model_validate(
        {
            "deploymentId": 42,
            "packageId": 7,
            "versionId": 9,
            "packageKey": "momentum",
            "packageName": "Momentum",
            "deploymentVersion": 1,
            "versionNo": 1,
            "versionLabel": "v1",
            "runtimeProfileKey": "strategy-spec-service-default",
            "status": "draft",
            "runtimeOverride": {},
            "runtimeState": {},
            "subscriptionBindings": [],
            "compatibilitySnapshot": {},
            "deploymentValidation": {},
        }
    )


class Repository:
    def __init__(self) -> None:
        self.record_event = AsyncMock()
        self.package_status = "published"
        self.version_state = "published"
        self.active: list[dict[str, object]] = []
        self.active_symbol: list[dict[str, object]] = []
        self.latest: dict[str, object] | None = None
        self.create_deployment = AsyncMock()

    async def get_package(self, _package_id):
        return {"id": 7, "lifecycle_status": self.package_status}

    async def get_version(self, _version_id):
        return {"id": 9, "package_id": 7, "state": self.version_state}

    async def find_screener_event_deployment(self, **_kwargs):
        return None

    async def active_screener_deployments(self, **kwargs):
        return self.active_symbol if kwargs.get("symbol") else self.active

    async def latest_screener_symbol_deployment(self, **_kwargs):
        return self.latest

    async def active_screener_origin_deployments_for_symbol(self, **_kwargs):
        return self.active_symbol


@pytest.mark.asyncio
async def test_screener_deployment_is_paper_draft_and_audited() -> None:
    repository = Repository()

    async def capability():
        return "ibkr-paper", {"environment": "PAPER", "asset_classes": ["STK"]}

    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        broker_capability_provider=capability,
    )
    service._validate_deployment_broker_capability = AsyncMock()
    service.create_deployment = AsyncMock(return_value=deployment())

    result = await service.create_deployment_from_screener_event(
        request(), idempotency_key="event-1:CREATE_DEPLOYMENT"
    )

    assert result.deployment.status == "draft"
    assert result.started is False
    create_request = service.create_deployment.await_args.args[0]
    assert create_request.symbol_override == "TEST"
    assert create_request.runtime_override["_screenerSource"]["paperOnly"] is True
    assert repository.record_event.await_args.kwargs["payload"]["actor"] == "admin"


@pytest.mark.asyncio
async def test_screener_deployment_blocks_live_and_deduplicates_event() -> None:
    repository = Repository()

    async def live_capability():
        return "ibkr-live", {"environment": "LIVE"}

    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        broker_capability_provider=live_capability,
    )
    with pytest.raises(ValueError, match="live_environment_blocked"):
        await service.create_deployment_from_screener_event(
            request(), idempotency_key="event-1:CREATE_DEPLOYMENT"
        )

    async def paper_capability():
        return "ibkr-paper", {"environment": "PAPER"}

    service._broker_capability_provider = paper_capability
    existing = deployment().model_dump(by_alias=False)
    repository.find_screener_event_deployment = AsyncMock(return_value=existing)
    result = await service.create_deployment_from_screener_event(
        request(), idempotency_key="event-1:CREATE_DEPLOYMENT"
    )
    assert result.deduplicated is True
    assert result.deployment.deployment_id == 42


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("guard", "expected"),
    [
        ("package", "package_not_published"),
        ("version", "version_not_published"),
        ("max_active", "max_active_reached"),
        ("duplicate", "symbol_already_active"),
        ("cooldown", "symbol_cooldown_active"),
    ],
)
async def test_screener_deployment_guards_fail_closed(
    guard: str, expected: str
) -> None:
    repository = Repository()
    if guard == "package":
        repository.package_status = "draft"
    elif guard == "version":
        repository.version_state = "retired"
    elif guard == "max_active":
        repository.active = [{"deployment_id": value} for value in range(3)]
    elif guard == "duplicate":
        repository.active_symbol = [{"deployment_id": 1}]
    else:
        repository.latest = {"created_at": datetime.now(timezone.utc).isoformat()}

    async def capability():
        return "ibkr-paper", {"environment": "PAPER", "asset_classes": ["STK"]}

    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        broker_capability_provider=capability,
    )
    service._validate_deployment_broker_capability = AsyncMock()
    service.create_deployment = AsyncMock(return_value=deployment())

    with pytest.raises(ValueError, match=expected):
        await service.create_deployment_from_screener_event(
            request(), idempotency_key="event-1:CREATE_DEPLOYMENT"
        )
    service.create_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_trade_rejects_second_active_deployment_for_symbol() -> None:
    repository = Repository()
    repository.active_symbol = [{"deployment_id": 41, "symbol_override": "TNON"}]
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    service._get_version_bundle_or_raise = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(
            manifest=SimpleNamespace(package_type="STRATEGY_DEFINITION_PACKAGE"),
            release_metadata=SimpleNamespace(spec_hash="spec-hash"),
        )
    )
    service._require_agent_provider_ready = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._validate_deployment_workflow = lambda *_args, **_kwargs: {}  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    service._build_runtime_state = lambda *_args, **_kwargs: {}  # type: ignore[method-assign]
    create_request = StrategySpecDeploymentCreateRequest.model_validate(
        {
            "packageId": 7,
            "versionId": 9,
            "symbolOverride": "TNON",
            "runtimeOverride": {
                "quantity": 1000,
                "maxCompletedTrades": 1,
                "_screenerSource": {"source": "manual-result-selection"},
            },
        }
    )

    with pytest.raises(ValueError, match="screener_deployment_symbol_already_active"):
        await service.create_deployment(create_request)

    repository.create_deployment.assert_not_awaited()


@pytest.mark.asyncio
async def test_spec_runtime_creation_does_not_apply_screener_symbol_limit() -> None:
    repository = Repository()
    repository.active_symbol = [{"deployment_id": 41, "symbol_override": "TNON"}]
    repository.create_deployment.return_value = deployment().model_dump(by_alias=False)
    service = StrategySpecService(repository=repository)  # type: ignore[arg-type]
    service._get_version_bundle_or_raise = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(
            manifest=SimpleNamespace(package_type="STRATEGY_DEFINITION_PACKAGE"),
            release_metadata=SimpleNamespace(spec_hash="spec-hash"),
        )
    )
    service._require_agent_provider_ready = AsyncMock(return_value=None)  # type: ignore[method-assign]
    service._validate_deployment_workflow = lambda *_args, **_kwargs: {}  # type: ignore[method-assign]
    service._build_subscription_bindings = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    service._build_runtime_state = lambda *_args, **_kwargs: {}  # type: ignore[method-assign]
    service._save_deployment_runtime_baseline_from_bundle = AsyncMock()  # type: ignore[method-assign]
    create_request = StrategySpecDeploymentCreateRequest.model_validate(
        {
            "packageId": 7,
            "versionId": 9,
            "symbolOverride": "TNON",
            "runtimeOverride": {},
        }
    )

    created = await service.create_deployment(create_request)

    assert created.deployment_id == 42
    repository.create_deployment.assert_awaited_once()
