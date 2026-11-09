from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.screeners.routes.runtime import router
from src.screeners.service import ScreenersService, _adjacent_trading_date
from src.screeners.settings import ScreenersSettings


class RuntimeRouteService(ScreenersService):
    def __init__(self) -> None:
        super().__init__(
            settings=ScreenersSettings(),
            repository=None,
            redis_client=None,
            broker_runner_resolver=None,  # type: ignore[arg-type]
            strategy_spec_resolver=None,  # type: ignore[arg-type]
        )
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def start_runtime(self, screener_id: str) -> dict[str, Any]:
        self.calls.append(("start", {"screenerId": screener_id}))
        return self._control(screener_id, state="PREPARING", enabled=True)

    async def pause_runtime(self, screener_id: str) -> dict[str, Any]:
        self.calls.append(("pause", {"screenerId": screener_id}))
        if screener_id == "already-paused":
            raise RuntimeError("screener_runtime_already_paused")
        return self._control(screener_id, state="PAUSED", enabled=True)

    async def resume_runtime(self, screener_id: str) -> dict[str, Any]:
        self.calls.append(("resume", {"screenerId": screener_id}))
        return self._control(screener_id, state="PREPARING", enabled=True)

    async def stop_runtime(self, screener_id: str) -> dict[str, Any]:
        self.calls.append(("stop", {"screenerId": screener_id}))
        return self._control(screener_id, state="STOPPED", enabled=False)

    async def runtime_state(self, screener_id: str) -> dict[str, Any]:
        return {
            "screener_id": screener_id,
            "state": "RUNNING",
            "enabled": True,
            "summary": {"candidateCount": 2},
        }

    async def runtime_candidates(
        self,
        screener_id: str,
        *,
        lifecycle: str | None,
        session_date: date | None,
        cycle_id: str | None,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        return {
            "screenerId": screener_id,
            "lifecycle": lifecycle,
            "sessionDate": session_date.isoformat() if session_date else None,
            "cycleId": cycle_id,
            "offset": offset,
            "limit": limit,
            "total": 1,
            "items": [{"symbol": "TEST"}],
        }

    async def runtime_candidate_calendar(
        self, screener_id: str, *, month: date
    ) -> dict[str, Any]:
        return {
            "month": month.strftime("%Y-%m"),
            "timezone": "America/New_York",
            "currentDate": "2026-08-14",
            "latestCandidateDate": "2026-08-13",
            "datesWithCandidates": ["2026-08-13"],
            "tradingDates": ["2026-08-13", "2026-08-14"],
        }

    async def runtime_events(
        self, screener_id: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        return {
            "screenerId": screener_id,
            "offset": offset,
            "limit": limit,
            "total": 1,
            "items": [{"eventType": "NEW_HIGH_OF_DAY"}],
        }

    async def runtime_logs(
        self, screener_id: str, *, offset: int, limit: int
    ) -> dict[str, Any]:
        return {
            "screenerId": screener_id,
            "offset": offset,
            "limit": limit,
            "total": 1,
            "items": [{"stage_key": "FILTER", "symbol_key": "conid:1"}],
        }

    async def event_actions(self, event_id: str) -> list[dict[str, Any]]:
        return [{"event_id": event_id, "status": "SENT"}]

    async def retry_event_notifications(self, event_id: str) -> list[dict[str, Any]]:
        self.calls.append(("retry-notifications", {"eventId": event_id}))
        return [{"event_id": event_id, "status": "PENDING"}]

    async def create_event_deployment(
        self, event_id: str, *, actor: str
    ) -> dict[str, Any]:
        self.calls.append(("create-deployment", {"eventId": event_id, "actor": actor}))
        return {"event_id": event_id, "status": "COMPLETED"}

    @staticmethod
    def _control(
        screener_id: str, *, state: str, enabled: bool
    ) -> dict[str, Any]:
        return {
            "screenerId": screener_id,
            "state": state,
            "enabled": enabled,
            "eventChannel": f"screeners:runtime:{screener_id}:events",
            "summaryChannel": "screeners:runtime:summaries",
        }


def _client() -> tuple[TestClient, RuntimeRouteService]:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    service = RuntimeRouteService()
    app.state.screeners_service = service
    return TestClient(app), service


def test_runtime_control_routes_return_accepted_contract() -> None:
    client, service = _client()

    for action, expected_state in (
        ("start", "PREPARING"),
        ("pause", "PAUSED"),
        ("resume", "PREPARING"),
        ("stop", "STOPPED"),
    ):
        response = client.post(
            f"/api/screeners/definitions/small-cap-hod/runtime/{action}"
        )
        assert response.status_code == 202
        assert response.json() == {
            "screenerId": "small-cap-hod",
            "state": expected_state,
            "enabled": action != "stop",
            "eventChannel": "screeners:runtime:small-cap-hod:events",
            "summaryChannel": "screeners:runtime:summaries",
        }

    assert [name for name, _payload in service.calls] == [
        "start",
        "pause",
        "resume",
        "stop",
    ]


def test_runtime_query_routes_preserve_pagination_and_filters() -> None:
    client, _service = _client()

    state = client.get("/api/screeners/definitions/small-cap-hod/runtime")
    candidates = client.get(
        "/api/screeners/definitions/small-cap-hod/runtime/candidates",
        params={"lifecycle": "WATCHING", "session_date": "2026-08-13", "cycle_id": "cycle-7", "offset": 3, "limit": 20},
    )
    events = client.get(
        "/api/screeners/definitions/small-cap-hod/runtime/events",
        params={"offset": 4, "limit": 10},
    )
    logs = client.get(
        "/api/screeners/definitions/small-cap-hod/runtime/logs",
        params={"offset": 2, "limit": 10},
    )

    assert state.status_code == 200
    assert state.json()["summary"]["candidateCount"] == 2
    assert candidates.status_code == 200
    assert candidates.json() == {
        "screenerId": "small-cap-hod",
        "lifecycle": "WATCHING",
        "sessionDate": "2026-08-13",
        "cycleId": "cycle-7",
        "offset": 3,
        "limit": 20,
        "total": 1,
        "items": [{"symbol": "TEST"}],
    }
    assert events.status_code == 200
    assert events.json()["items"][0]["eventType"] == "NEW_HIGH_OF_DAY"
    assert logs.status_code == 200
    assert logs.json()["items"][0]["stage_key"] == "FILTER"

    calendar = client.get(
        "/api/screeners/definitions/small-cap-hod/runtime/candidate-calendar",
        params={"month": "2026-08-01"},
    )
    assert calendar.status_code == 200
    assert calendar.json()["datesWithCandidates"] == ["2026-08-13"]


def test_runtime_route_maps_domain_conflict_and_query_validation() -> None:
    client, _service = _client()

    conflict = client.post(
        "/api/screeners/definitions/already-paused/runtime/pause"
    )
    invalid_page = client.get(
        "/api/screeners/definitions/small-cap-hod/runtime/events",
        params={"limit": 101},
    )

    assert conflict.status_code == 409
    assert conflict.json() == {
        "detail": {"code": "screener_runtime_already_paused"}
    }
    assert invalid_page.status_code == 422


def test_candidate_date_navigation_skips_us_market_holidays() -> None:
    assert _adjacent_trading_date(date(2026, 8, 16), direction=-1) == date(2026, 8, 14)
    assert _adjacent_trading_date(date(2026, 7, 2), direction=1) == date(2026, 7, 6)
    assert _adjacent_trading_date(date(2026, 7, 6), direction=-1) == date(2026, 7, 2)


def test_event_action_routes_preserve_actor_and_explicit_retry() -> None:
    client, service = _client()

    actions = client.get("/api/screeners/events/event-1/actions")
    retry = client.post("/api/screeners/events/event-1/notifications/retry")
    deployment = client.post(
        "/api/screeners/events/event-1/deployments",
        headers={"X-ATI-Actor": "admin-7"},
    )

    assert actions.status_code == 200
    assert actions.json()["items"][0]["status"] == "SENT"
    assert retry.status_code == 202
    assert deployment.status_code == 200
    assert service.calls[-1] == (
        "create-deployment",
        {"eventId": "event-1", "actor": "admin-7"},
    )


def test_mobile_candidate_projection_preserves_query_and_omits_unused_fields():
    from copy import deepcopy
    from unittest.mock import AsyncMock
    source = {'total': 10, 'offset': 0, 'limit': 4, 'timezone': 'America/New_York',
              'download_body': 'must not return', 'items': [
        {'symbol': 'TEST', 'symbol_key': 'STK:TEST', 'lifecycle': 'CANDIDATE',
         'cycle_id': 'fixture-cycle', 'cycle_at': '2026-11-09T10:00:00Z',
         'fields': {'price': 12.5, 'change_pct': 1.2, 'score': 90, 'news_body': 'must not return'},
         'raw_provider_payload': {'private': 'must not return'}}]}
    before = deepcopy(source)
    client, service = _client()
    service.runtime_candidates = AsyncMock(return_value=source)
    response = client.get('/api/screeners/definitions/test/runtime/candidates',
                          params={'view': 'mobile', 'limit': 4, 'lifecycle': 'CANDIDATE'})
    assert response.status_code == 200
    data = response.json()
    assert data['total'] == 10
    assert set(data['items'][0]['fields']) == {'price', 'change_pct', 'score'}
    assert 'must not return' not in response.text
    assert service.runtime_candidates.call_args.kwargs['limit'] == 4
    assert service.runtime_candidates.call_args.kwargs['lifecycle'] == 'CANDIDATE'
    assert source == before
    full = client.get('/api/screeners/definitions/test/runtime/candidates')
    assert full.json() == source
