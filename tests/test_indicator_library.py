from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.indicator_library.models import IndicatorWrite
from src.indicator_library.service import IndicatorLibraryService
from src.indicator_library.repository import IndicatorLibraryRepository
from src.server.routes import indicators as indicator_routes
from src.server.security import AuthenticatedUser
from types import SimpleNamespace


class _MemoryConfigIndicatorRepository(IndicatorLibraryRepository):
    def __init__(self) -> None:
        super().__init__(lambda: None, encryption_secret="test-secret")
        self.payloads: dict[str, list[dict[str, object]]] = {}

    async def _load_records(self, owner: str) -> list[dict[str, object]]:
        return copy.deepcopy(self.payloads.get(owner, []))

    async def _save_records(self, owner: str, records: list[dict[str, object]]) -> None:
        self.payloads[owner] = copy.deepcopy(records)


@pytest.mark.asyncio
async def test_indicator_library_crud_encrypts_source_in_config_and_checks_revision() -> None:
    repository = _MemoryConfigIndicatorRepository()
    service = IndicatorLibraryService(repository=repository)
    source = '//@version=6\nindicator("EMA")\nplot(close)'
    created = await service.create(
        "alice",
        IndicatorWrite(
            name="EMA",
            sourceCode=source,
            pineVersion="6",
            validationStatus="valid",
        ),
    )
    assert created.revision == 1
    assert created.source_code == source
    assert source not in json.dumps(repository.payloads)
    assert repository.payloads["alice"][0]["sourceCiphertext"]
    assert IndicatorLibraryRepository.config_key("alice").startswith("indicators.library.")

    summaries, has_more = await service.list(
        "alice", query="ema", status="valid", offset=0, limit=50
    )
    assert [item.id for item in summaries] == [created.id]
    assert has_more is False
    assert not hasattr(summaries[0], "source_code")

    updated = await service.update(
        "alice",
        created.id,
        IndicatorWrite(name="EMA trend", sourceCode=source + "\n", pineVersion="6"),
        1,
    )
    assert updated.revision == 2

    with pytest.raises(RuntimeError, match="indicator_revision_conflict"):
        await service.update(
            "alice",
            created.id,
            IndicatorWrite(name="stale", sourceCode=source + "\n\n"),
            1,
        )

    await service.delete("alice", created.id)
    with pytest.raises(KeyError, match="indicator_not_found"):
        await service.get("alice", created.id)


def test_indicator_routes_support_crud_and_if_match() -> None:
    app = FastAPI()
    app.state.settings = SimpleNamespace(jwt_secret="route-secret")
    app.state.indicator_library_service = IndicatorLibraryService(
        repository=_MemoryConfigIndicatorRepository()
    )

    @app.middleware("http")
    async def attach_user(request: Request, call_next):  # noqa: ANN001
        now = datetime.now(timezone.utc)
        request.state.user = AuthenticatedUser("alice", (), now, now + timedelta(hours=1))
        return await call_next(request)

    app.include_router(indicator_routes.router)
    with TestClient(app) as client:
        empty = client.get("/api/indicators?q=&limit=10")
        assert empty.status_code == 200
        assert empty.json() == {"items": [], "nextCursor": None}
        payload = {
            "name": "EMA",
            "sourceCode": '//@version=6\nindicator("EMA")\nplot(close)',
            "pineVersion": "6",
            "validationStatus": "valid",
        }
        created = client.post("/api/indicators", json=payload)
        assert created.status_code == 201
        indicator_id = created.json()["id"]
        assert client.get("/api/indicators").json()["items"][0]["sourceHash"]
        assert "sourceCode" not in client.get("/api/indicators").json()["items"][0]
        duplicate = client.post("/api/indicators", json=payload)
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["existingId"] == indicator_id
        assert client.get(f"/api/indicators/{indicator_id}").json()["sourceCode"] == payload["sourceCode"]
        payload["name"] = "EMA trend"
        updated = client.put(f"/api/indicators/{indicator_id}", json=payload, headers={"If-Match": "1"})
        assert updated.status_code == 200
        assert updated.json()["revision"] == 2
        stale = client.put(f"/api/indicators/{indicator_id}", json=payload, headers={"If-Match": "1"})
        assert stale.status_code == 409
        assert client.delete(f"/api/indicators/{indicator_id}").status_code == 204
