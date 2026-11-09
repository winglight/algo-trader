from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from src.screeners.application import ScreenersResources, create_app
from src.screeners.compiler import CompiledScreenerPlan, ScreenerDefinition
from src.screeners.settings import ScreenersSettings
from algo_trader_broker_sdk.dto import ScreenerSnapshot
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]
CATALOG_VERSION = "ib:catalog:test"


class FakeRedis:
    async def ping(self) -> bool:
        return True

    async def publish(self, _channel: str, _message: str) -> int:
        return 1


class FakeBroker:
    closed = False

    async def manifest(self) -> dict[str, object]:
        return {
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

    async def close(self) -> None:
        self.closed = True

    async def stream_discovery(self, request):
        async def snapshots():
            yield ScreenerSnapshot(
                source_key=request.source_key,
                rows=(),
                received_at=datetime.now(timezone.utc),
            )

        return snapshots()


class MemoryRepository:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.previews: dict[str, dict[str, Any]] = {}
        self.active_catalog_version = CATALOG_VERSION
        self.catalog_items = {
            ("discovery_source", "TOP_PERC_GAIN"): {},
            ("native_field", "priceAbove"): {},
            ("native_field", "priceBelow"): {},
        }

    async def ping(self) -> bool:
        return True

    async def create_definition(
        self, definition: ScreenerDefinition, *, actor: str
    ) -> dict[str, Any]:
        assert actor == "platform-admin"
        self.records[definition.id] = {
            "definition": definition.model_dump(mode="json"),
            "compiledPlan": None,
            "revision": definition.revision,
        }
        return copy.deepcopy(self.records[definition.id])

    async def get_definition(self, screener_id: str) -> dict[str, Any]:
        if screener_id not in self.records:
            raise KeyError("screener_definition_not_found")
        return copy.deepcopy(self.records[screener_id])

    async def list_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "screener_id": key,
                "name": value["definition"]["name"],
                "revision": value["definition"]["revision"],
            }
            for key, value in self.records.items()
        ]

    async def update_definition(
        self,
        definition: ScreenerDefinition,
        *,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        current = self.records[definition.id]
        if current["definition"]["revision"] != expected_revision:
            raise RuntimeError("screener_revision_conflict")
        payload = definition.model_dump(mode="json")
        payload["revision"] = expected_revision + 1
        current.update(
            {"definition": payload, "compiledPlan": None, "revision": expected_revision + 1}
        )
        assert actor == "platform-admin"
        return copy.deepcopy(current)

    async def active_catalog_items(
        self, provider: str
    ) -> tuple[str, dict[tuple[str, str], dict[str, object]]]:
        assert provider == "ib"
        return self.active_catalog_version, copy.deepcopy(self.catalog_items)

    async def save_compiled_plan(
        self,
        screener_id: str,
        *,
        revision: int,
        plan: CompiledScreenerPlan,
    ) -> None:
        assert self.records[screener_id]["definition"]["revision"] == revision
        self.records[screener_id]["compiledPlan"] = plan.model_dump(mode="json")

    async def fail_interrupted_previews(self) -> int:
        return 0

    async def create_preview_run(
        self, screener_id: str, *, revision: int, through_stage: str
    ) -> dict[str, Any]:
        run_id = "preview-route-1"
        self.previews[run_id] = {
            "run_id": run_id,
            "screener_id": screener_id,
            "revision": revision,
            "throughStage": through_stage,
            "status": "QUEUED",
        }
        return copy.deepcopy(self.previews[run_id])

    async def begin_preview_run(self, run_id: str) -> None:
        self.previews[run_id]["status"] = "RUNNING"

    async def finish_preview_run(
        self, run_id: str, *, status: str, counts: dict[str, Any]
    ) -> None:
        self.previews[run_id].update(status=status, counts=counts)

    async def preview_cancel_requested(self, run_id: str) -> bool:
        return self.previews[run_id]["status"] == "CANCELLING"

    async def save_preview_stage(self, run_id: str, **kwargs: Any) -> None:
        self.previews[run_id].setdefault("stages", []).append(kwargs)

    async def get_preview_run(self, run_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.previews[run_id])

    async def request_preview_cancel(self, run_id: str) -> dict[str, Any]:
        self.previews[run_id]["status"] = "CANCELLING"
        return copy.deepcopy(self.previews[run_id])

    async def preview_stage_symbols(
        self, run_id: str, stage_key: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        return {"items": [], "offset": offset, "limit": limit, "total": 0}


def _definition() -> dict[str, Any]:
    fixture = json.loads(
        (ROOT / "tests/screeners/fixtures/screener_contract_examples.json").read_text(
            encoding="utf-8"
        )
    )["definition"]
    fixture["discoverySources"][0]["catalogVersion"] = CATALOG_VERSION
    fixture["fields"] = [{"key": key} for key in fixture["fields"]]
    return fixture


def _app(repository: MemoryRepository, broker: FakeBroker):
    settings = replace(
        ScreenersSettings(),
        service_registry_enabled=False,
        service_discovery_enabled=False,
        retention_cleanup_enabled=False,
        catalog_sync_enabled=False,
    )
    return create_app(
        settings=settings,
        resources=ScreenersResources(
            repository=repository,  # type: ignore[arg-type]
            redis_client=FakeRedis(),
            broker_runner_client=broker,  # type: ignore[arg-type]
            broker_runner_resolver=ServiceConfigResolver(
                "broker-runner", explicit_base_url="http://broker-runner:8115"
            ),
            strategy_spec_resolver=ServiceConfigResolver(
                "strategy-spec", explicit_base_url="http://strategy-spec:8114"
            ),
        ),
    )


def test_definition_revision_compile_and_legacy_binding_metadata_routes() -> None:
    repository = MemoryRepository()
    broker = FakeBroker()
    headers = {"X-Actor-ID": "platform-admin"}
    definition = _definition()

    with TestClient(_app(repository, broker)) as client:
        created = client.post(
            "/screeners/definitions", json=definition, headers=headers
        )
        compiled = client.post(
            f"/screeners/definitions/{definition['id']}/compile"
        )
        preview = client.post(
            f"/screeners/definitions/{definition['id']}/previews",
            json={"throughStage": "DISCOVERY", "maxSymbols": 10},
        )
        updated_body = copy.deepcopy(definition)
        updated_body["name"] = "Updated HOD Momentum"
        updated = client.patch(
            f"/screeners/definitions/{definition['id']}",
            json=updated_body,
            headers={**headers, "If-Match": '"1"'},
        )
        changed_binding = copy.deepcopy(updated.json()["definition"])
        changed_binding["adapterBinding"]["connectionProfileId"] = "different"
        immutable = client.patch(
            f"/screeners/definitions/{definition['id']}",
            json=changed_binding,
            headers={**headers, "If-Match": "2"},
        )

    assert created.status_code == 201
    assert compiled.status_code == 200
    assert compiled.json()["discoveryCombination"] == "ALL"
    assert preview.status_code == 202
    assert preview.json() == {
        "runId": "preview-route-1",
        "screenerId": definition["id"],
        "revision": 1,
        "status": "QUEUED",
        "throughStage": "DISCOVERY",
        "actionsDisabled": True,
        "eventChannel": "screeners:preview:preview-route-1:events",
    }
    assert updated.status_code == 200
    assert updated.json()["definition"]["revision"] == 2
    assert immutable.status_code == 200
    assert immutable.json()["definition"]["revision"] == 3
    assert broker.closed is True


def test_compile_uses_saved_definition_without_loading_catalog_metadata() -> None:
    class UnavailableCatalogRepository(MemoryRepository):
        async def active_catalog_items(
            self, provider: str
        ) -> tuple[str, dict[tuple[str, str], dict[str, object]]]:
            raise RuntimeError(f"{provider}_catalog_unavailable")

    repository = UnavailableCatalogRepository()
    broker = FakeBroker()
    definition = _definition()
    definition["discoverySources"][0]["catalogVersion"] = "ib:catalog:retired"
    definition["discoverySources"][0]["parameterOperators"] = {
        "priceAbove": "GTE",
        "priceBelow": "LTE",
    }

    with TestClient(_app(repository, broker)) as client:
        created = client.post(
            "/screeners/definitions",
            json=definition,
            headers={"X-Actor-ID": "platform-admin"},
        )
        compiled = client.post(
            f"/screeners/definitions/{definition['id']}/compile"
        )

    assert created.status_code == 201
    assert compiled.status_code == 200
    assert compiled.json()["tasks"][0]["input"]["parameterOperators"] == {
        "priceAbove": "GTE",
        "priceBelow": "LTE",
    }


def test_update_normalizes_legacy_multi_scan_revision() -> None:
    repository = MemoryRepository()
    broker = FakeBroker()
    headers = {"X-Actor-ID": "platform-admin"}
    definition = _definition()

    with TestClient(_app(repository, broker)) as client:
        created = client.post(
            "/screeners/definitions", json=definition, headers=headers
        )
        assert created.status_code == 201
        legacy_source = copy.deepcopy(definition["discoverySources"][0])
        legacy_source.update(id="legacy-second-source", catalogKey="HOT_BY_VOLUME")
        repository.records[definition["id"]]["definition"][
            "discoverySources"
        ].append(legacy_source)

        updated_body = copy.deepcopy(definition)
        updated_body["name"] = "Normalized Primary Scan"
        updated = client.patch(
            f"/screeners/definitions/{definition['id']}",
            json=updated_body,
            headers={**headers, "If-Match": "1"},
        )

    assert updated.status_code == 200
    assert updated.json()["definition"]["revision"] == 2
    assert len(updated.json()["definition"]["discoverySources"]) == 1


def test_unsaved_definition_can_start_preview_without_being_persisted() -> None:
    repository = MemoryRepository()
    broker = FakeBroker()
    definition = _definition()
    definition["id"] = "unsaved-draft"

    with TestClient(_app(repository, broker)) as client:
        response = client.post(
            "/screeners/previews",
            json={
                "definition": definition,
                "throughStage": "DISCOVERY",
                "maxSymbols": 10,
            },
        )

    assert response.status_code == 202
    assert response.json()["runId"].startswith("draft-preview-")
    assert response.json()["screenerId"] == "unsaved-draft"
    assert response.json()["actionsDisabled"] is True
    assert "unsaved-draft" not in repository.records


def test_conditions_query_does_not_return_execution_configuration_or_change_definition() -> None:
    repository = MemoryRepository()
    definition = _definition()
    with TestClient(_app(repository, FakeBroker())) as client:
        created = client.post("/screeners/definitions", json=definition,
                              headers={"X-Actor-ID": "platform-admin"})
        assert created.status_code == 201
        before = client.get(f"/screeners/definitions/{definition['id']}").json()
        response = client.get(f"/screeners/definitions/{definition['id']}?view=conditions")
        after = client.get(f"/screeners/definitions/{definition['id']}").json()
        missing = client.get("/screeners/definitions/does-not-exist?view=conditions")
    assert response.status_code == 200
    assert set(response.json()) == {"filters"}
    assert response.json()["filters"] == [
        {key: value for key, value in row.items() if key in {"fieldKey", "operator", "op", "value"}}
        for row in before["definition"]["filters"]
    ]
    assert after == before
    assert missing.status_code == 404
