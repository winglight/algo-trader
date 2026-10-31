from __future__ import annotations

import asyncio
import ast
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from src.screeners.application import ScreenersResources, _redis_settings, create_app
from src.screeners.compiler import CompiledScreenerPlan, ScreenerDefinition
from src.screeners.repository import SCREENERS_SCHEMA_TABLES, ScreenersRepository
from src.screeners.preview import TransientPreviewRepository
from src.screeners.service import ScreenersService
from src.screeners.settings import ScreenersSettings
from src.screeners.stream_consumer import (
    ScreenerStreamSequenceError,
    StreamSequenceTracker,
)

from .test_compiler import _definition


ROOT = Path(__file__).resolve().parents[2]


class FakeRepository:
    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready
        self.plan = {
            "stage_symbol_results": 12,
            "run_stages": 3,
            "candidates": 4,
            "symbol_display_cache": 5,
        }
        self.cleanup_calls: list[datetime] = []

    async def ping(self) -> bool:
        return self.ready

    async def retention_plan(self, cutoff: datetime) -> dict[str, int]:
        assert cutoff.tzinfo is not None
        return dict(self.plan)

    async def cleanup_retention(self, cutoff: datetime) -> dict[str, int]:
        self.cleanup_calls.append(cutoff)
        return dict(self.plan)


class FakeRedis:
    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready

    async def ping(self) -> bool:
        return self.ready


class FakeBrokerRunnerClient:
    def __init__(self, manifest: dict[str, object]) -> None:
        self._manifest = manifest
        self.closed = False

    async def manifest(self) -> dict[str, object]:
        return dict(self._manifest)

    async def close(self) -> None:
        self.closed = True


def _settings(**changes: object) -> ScreenersSettings:
    defaults = ScreenersSettings(
        service_registry_enabled=False,
        service_discovery_enabled=False,
        retention_cleanup_enabled=False,
    )
    return replace(defaults, **changes)


def _resolver(name: str, url: str | None) -> ServiceConfigResolver:
    return ServiceConfigResolver(name, explicit_base_url=url)


def _resources(
    *,
    repository: FakeRepository | None = None,
    redis_client: FakeRedis | None = None,
    broker_url: str | None = None,
    strategy_url: str | None = None,
    broker_runner_client: FakeBrokerRunnerClient | None = None,
) -> ScreenersResources:
    return ScreenersResources(
        repository=repository,  # type: ignore[arg-type]
        redis_client=redis_client,
        broker_runner_resolver=_resolver("broker-runner", broker_url),
        strategy_spec_resolver=_resolver("strategy-spec", strategy_url),
        broker_runner_client=broker_runner_client,  # type: ignore[arg-type]
    )


def test_redis_url_query_numeric_options_are_typed() -> None:
    settings = _redis_settings(
        "redis://redis:6379/0?socket_connect_timeout=2.5&socket_timeout=3&max_connections=20"
    )

    assert settings.extra_options["socket_connect_timeout"] == 2.5
    assert settings.extra_options["socket_timeout"] == 3.0
    assert settings.extra_options["max_connections"] == 20


def test_liveness_stays_up_and_readiness_names_missing_dependencies() -> None:
    app = create_app(settings=_settings(), resources=_resources())

    with TestClient(app) as client:
        health = client.get("/healthz")
        readiness = client.get("/readyz")

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "screeners"}
    assert readiness.status_code == 503
    payload = readiness.json()
    assert payload["status"] == "not_ready"
    assert payload["dependencies"]["database"]["code"] == (
        "screeners_database_unavailable"
    )
    assert payload["dependencies"]["redis"]["code"] == "screeners_redis_unavailable"
    assert payload["dependencies"]["brokerRunner"]["code"] == (
        "screeners_broker_runner_unavailable"
    )
    assert payload["dependencies"]["strategySpec"]["code"] == (
        "screeners_strategy_spec_unavailable"
    )


def test_direct_service_calls_do_not_require_gateway_secret() -> None:
    app = create_app(
        settings=_settings(
            admin_preview_enabled=True,
            gateway_shared_secret="gateway-only-secret",
        ),
        resources=_resources(),
    )

    with TestClient(app) as client:
        direct = client.get("/screeners/definitions")
        with_user = client.get(
            "/screeners/definitions",
            headers={"Authorization": "Bearer current-user-token"},
        )

    # Both calls reach the domain handler; the fixture has no database.
    assert direct.status_code == with_user.status_code == 503
    assert direct.json()["detail"]["code"] == "screeners_database_unavailable"
    assert with_user.json()["detail"]["code"] == "screeners_database_unavailable"


@pytest.mark.asyncio
async def test_completed_draft_preview_cancel_is_idempotent() -> None:
    service = ScreenersService(
        settings=_settings(),
        repository=None,
        redis_client=None,
        broker_runner_resolver=_resolver("broker-runner", None),
        strategy_spec_resolver=_resolver("strategy-spec", None),
    )
    transient = TransientPreviewRepository()
    record = await transient.create_preview_run(
        "draft", revision=1, through_stage="FILTERS"
    )
    run_id = str(record["run_id"])
    await transient.begin_preview_run(run_id)
    await transient.finish_preview_run(run_id, status="FAILED", counts={})
    service._draft_preview_repositories[run_id] = transient

    result = await service.cancel_preview(run_id)

    assert result == {
        "runId": run_id,
        "status": "FAILED",
        "previewCancelled": False,
        "enrichmentTasksCancelled": 0,
        "alreadyTerminal": True,
    }


@pytest.mark.asyncio
async def test_draft_preview_status_wait_recovers_a_missed_terminal_event() -> None:
    service = ScreenersService(
        settings=_settings(),
        repository=None,
        redis_client=None,
        broker_runner_resolver=_resolver("broker-runner", None),
        strategy_spec_resolver=_resolver("strategy-spec", None),
    )
    transient = TransientPreviewRepository()
    record = await transient.create_preview_run(
        "draft", revision=1, through_stage="FILTERS"
    )
    run_id = str(record["run_id"])
    service._draft_preview_repositories[run_id] = transient

    async def complete() -> None:
        await asyncio.sleep(0)
        await transient.begin_preview_run(run_id)
        await transient.finish_preview_run(
            run_id, status="COMPLETED", counts={"stagesCompleted": 1}
        )

    task = asyncio.create_task(complete())
    result = await service.preview(run_id, wait_seconds=1)
    await task

    assert result["status"] == "COMPLETED"
    assert result["counts"] == {"stagesCompleted": 1}


@pytest.mark.asyncio
async def test_runtime_recovery_reuses_validated_plan_without_live_broker_probe() -> None:
    definition = ScreenerDefinition.model_validate(_definition())
    plan = CompiledScreenerPlan(
        definitionId=definition.id,
        definitionRevision=definition.revision,
        definitionHash="persisted-plan",
        adapterBinding=definition.adapterBinding,
        tasks=[],
        featurePlan=[],
        filters=[item.model_dump(mode="json") for item in definition.filters],
        detector=(
            definition.detector.model_dump(mode="json")
            if definition.detector is not None
            else None
        ),
        runtime=definition.runtime.model_dump(mode="json"),
        actions=definition.actions.model_dump(mode="json"),
        estimatedCost={},
    )

    class RecoveryRepository(FakeRepository):
        async def get_definition(self, screener_id: str) -> dict[str, object]:
            assert screener_id == definition.id
            return {
                "definition": definition.model_dump(mode="json"),
                "compiledPlan": plan.model_dump(mode="json"),
            }

    class UnavailableBroker:
        calls = 0

        async def manifest(self) -> dict[str, object]:
            self.calls += 1
            raise RuntimeError("All connection attempts failed")

    class RecoveryCoordinator:
        loaded: tuple[ScreenerDefinition, CompiledScreenerPlan] | None = None

        async def recover(self, *, definition_loader):
            self.loaded = await definition_loader(definition.id)
            return {"recovered": 1, "failed": 0}

    broker = UnavailableBroker()
    coordinator = RecoveryCoordinator()
    service = ScreenersService(
        settings=_settings(),
        repository=RecoveryRepository(),  # type: ignore[arg-type]
        redis_client=None,
        broker_runner_resolver=_resolver("broker-runner", "http://broker-runner:8115"),
        strategy_spec_resolver=_resolver("strategy-spec", None),
        broker_runner_client=broker,  # type: ignore[arg-type]
        runtime_coordinator=coordinator,  # type: ignore[arg-type]
    )

    result = await service.recover_runtimes()

    assert result == {"recovered": 1, "failed": 0}
    assert broker.calls == 0
    assert coordinator.loaded == (definition, plan)


def test_readiness_and_capabilities_are_stable_contracts() -> None:
    app = create_app(
        settings=_settings(retention_days=7),
        resources=_resources(
            repository=FakeRepository(),
            redis_client=FakeRedis(),
            broker_url="http://broker-runner:8115",
            strategy_url="http://strategy-spec:8114",
        ),
    )

    with TestClient(app) as client:
        readiness = client.get("/readyz")
        capabilities = client.get("/capabilities")
        retention = client.get("/internal/retention/plan")

    assert readiness.status_code == 200
    assert readiness.json()["status"] == "ready"
    assert all(
        item["ready"] for item in readiness.json()["dependencies"].values()
    )
    assert capabilities.status_code == 200
    assert capabilities.json() == {
        "schemaVersion": "screener.service-capabilities.v1",
        "serviceVersion": "0.1.0",
        "definitionSchemaVersions": ["screener.definition.v1"],
        "physicalTaskSchemaVersions": ["screener.physical-task.v1"],
        "adapterBindingImmutable": False,
        "discoveryCombination": "ALL",
        "filterCombination": "ALL",
        "traceRetentionDays": 7,
    }
    assert retention.status_code == 200
    assert retention.json()["dryRun"] is True
    assert retention.json()["stageSymbolResults"] == 12
    assert retention.json()["runStages"] == 3
    assert retention.json()["candidates"] == 4
    assert retention.json()["symbolDisplayCache"] == 5


@pytest.mark.asyncio
async def test_retention_cleanup_deletes_candidate_data_and_detailed_stage_trace() -> None:
    repository = FakeRepository()
    service = ScreenersService(
        settings=_settings(retention_days=7),
        repository=repository,  # type: ignore[arg-type]
        redis_client=FakeRedis(),
        broker_runner_resolver=_resolver("broker-runner", "http://broker-runner:8115"),
        strategy_spec_resolver=_resolver("strategy-spec", "http://strategy-spec:8114"),
    )

    result = await service.retention(dry_run=False)

    assert result.dryRun is False
    assert result.stageSymbolResults == 12
    assert result.runStages == 3
    assert result.candidates == 4
    assert result.symbolDisplayCache == 5
    assert len(repository.cleanup_calls) == 1


def test_stream_sequence_tracker_rejects_gaps_per_stream() -> None:
    tracker = StreamSequenceTracker()
    tracker.accept({"stream_id": "scanner-a", "sequence": 1})
    tracker.accept({"stream_id": "scanner-a", "sequence": 2})
    tracker.accept({"stream_id": "scanner-b", "sequence": 1})

    with pytest.raises(ScreenerStreamSequenceError) as error:
        tracker.accept({"stream_id": "scanner-a", "sequence": 4})

    assert error.value.code == "screeners_stream_sequence_gap"


def test_active_adapter_capability_endpoint_uses_unified_projection() -> None:
    manifest = {
        "adapter_id": "ibkr_paper",
        "display_name": "IBKR Paper Adapter",
        "adapter_version": "0.2.0",
        "environment": "PAPER",
        "capabilities": {
            "supports_screener": True,
            "native": {
                "screener": {"provider": "ib"},
                "scanner": {
                    "supported": True,
                    "streaming": True,
                    "maxConcurrentSubscriptions": 10,
                    "maxRowsPerSnapshot": 50,
                },
            },
        },
    }
    broker_client = FakeBrokerRunnerClient(manifest)
    app = create_app(
        settings=_settings(),
        resources=_resources(
            repository=FakeRepository(),
            redis_client=FakeRedis(),
            broker_url="http://broker-runner:8115",
            strategy_url="http://strategy-spec:8114",
            broker_runner_client=broker_client,
        ),
    )

    with TestClient(app) as client:
        response = client.get("/screeners/adapters/current/capability")

    assert response.status_code == 200
    assert response.json()["adapter"]["provider"] == "ib"
    assert response.json()["steps"]["discovery"]["combination"] == ["ALL"]
    assert response.json()["v1StartAllowed"] is True
    assert broker_client.closed is True


def test_screeners_package_has_no_vendor_or_direct_ib_imports() -> None:
    forbidden_prefixes = (
        "ib_async",
        "ib_insync",
        "src.ib",
        "src.broker_adapters",
        "algo_trader_broker_adapter_ibkr_paper",
    )
    violations: list[str] = []
    for path in sorted((ROOT / "src" / "screeners").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                if module.startswith(forbidden_prefixes):
                    violations.append(f"{path.relative_to(ROOT)}:{module}")
    assert violations == []


def test_repository_requires_the_complete_schema_and_never_creates_it() -> None:
    assert {'screeners_definitions','screeners_runs','screeners_run_stages','screeners_symbol_field_cache'} <= SCREENERS_SCHEMA_TABLES
    source = Path(ScreenersRepository.__module__.replace(".", "/") + ".py")
    repository_text = (ROOT / source).read_text(encoding="utf-8").upper()
    assert "CREATE TABLE" not in repository_text
    assert "ALTER TABLE" not in repository_text
