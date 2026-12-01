from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings
from src.broker_adapters.sim import create_adapter


def test_runner_delegates_opaque_calendar_query_to_active_adapter_once(monkeypatch):
    adapter = create_adapter({})
    rows = [{"matchingIntervals": [{"startTime": "2026-11-27T09:00:00Z", "endTime": "2026-11-27T18:00:00Z"}]}]
    adapter.request_session_calendar = AsyncMock(return_value=rows)
    monkeypatch.setattr('src.broker_runner.application.load_adapter',lambda *args,**kwargs:adapter)
    settings = BrokerRunnerSettings(profile_registry_enabled=False,service_registry_enabled=False,redis_url=None)
    with TestClient(create_app(settings)) as client:
        payload = dict(contract={'opaqueContractKey':'native'},symbol='SPY',session='RTH',timestamp='2026-11-27T15:00:00Z')
        response = client.post('/broker/contracts/session-calendar',json=payload)
        assert response.status_code == 200 and response.json() == rows
        assert adapter.request_session_calendar.await_count == 1
        assert adapter.request_session_calendar.await_args.args == ({'opaqueContractKey':'native'},)
        response = client.post('/broker/contracts/session-calendar',json={**payload,'timestamp':'2026-11-27T15:00:00'})
        assert response.status_code == 400
        assert adapter.request_session_calendar.await_count == 1
