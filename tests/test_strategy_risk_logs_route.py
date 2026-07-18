import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.server.logs import LogReader
from ati_shared_sdk.common.log_files import LogFileTool
from src.strategy import routes as strategy_routes


def _write_risk_log(path, strategy_id: int, count: int) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for index in range(count):
            payload = {
                "timestamp": f"2026-03-11T08:00:{index:02d}Z",
                "level": "INFO",
                "logger": "strategy.risk",
                "message": f"risk event {index}",
                "event": "strategy.risk.evaluated",
                "strategy_id": strategy_id,
                "payload": {
                    "strategy_id": strategy_id,
                    "risk_status": "allowed",
                    "risk_action": "risk_evaluate",
                },
            }
            handle.write(json.dumps(payload) + "\n")


def test_log_file_tool_iter_lines_reverse_returns_latest_lines_first(tmp_path) -> None:
    log_path = tmp_path / "strategy_risk.log"
    log_path.write_text("first\nsecond\nthird\n", encoding="utf-8")

    lines = list(LogFileTool(log_path).iter_lines_reverse())

    assert lines == ["third", "second", "first"]


@pytest.mark.asyncio
async def test_get_strategy_risk_logs_uses_reverse_scan(tmp_path, monkeypatch) -> None:
    risk_log = tmp_path / "strategy_risk.log"
    _write_risk_log(risk_log, strategy_id=4, count=6)

    request = MagicMock()
    request.app = MagicMock()
    request.app.state = MagicMock()

    repository = AsyncMock()
    record = MagicMock()
    record.id = 4
    record.name = "BuyTheDip"
    record.title = "BuyTheDip"
    repository.get_record.return_value = record
    request.app.state.strategy_repository = repository

    resources = MagicMock()
    logging_config = MagicMock()
    logging_config.resolve_log_path.return_value = tmp_path / "missing.log"
    resources.logging_config = logging_config
    request.app.state.strategy_resources = resources

    monkeypatch.setattr(strategy_routes, "resolve_strategy_risk_log_path", lambda: risk_log)

    def _fail_iter_entries(self):
        raise AssertionError("full log scan should not be used for risk-logs")

    monkeypatch.setattr(LogReader, "iter_entries", _fail_iter_entries)

    response = await strategy_routes.get_strategy_risk_logs(
        4,
        request,
        page=1,
        page_size=2,
        limit=None,
    )

    assert response.page == 1
    assert response.page_size == 2
    assert response.has_next is True
    assert response.total >= 3
    assert [entry.message for entry in response.entries] == [
        "risk event 5",
        "risk event 4",
    ]


@pytest.mark.asyncio
async def test_list_llm_logs_initializes_log_store_lazily(tmp_path, monkeypatch) -> None:
    request = MagicMock()
    request.app = MagicMock()
    request.app.state = SimpleNamespace()

    log_path = tmp_path / "llm_requests.log"
    monkeypatch.setattr(strategy_routes, "resolve_llm_log_path", lambda: log_path)

    response = await strategy_routes.list_llm_logs(
        request,
        limit=80,
        day=None,
        module=None,
        group=None,
        template_id=None,
    )

    assert response["total"] == 0
    assert response["items"] == []
    assert getattr(request.app.state, "llm_log_store", None) is not None


@pytest.mark.asyncio
async def test_get_llm_log_returns_exact_entry(tmp_path, monkeypatch) -> None:
    request = MagicMock()
    request.app = MagicMock()
    request.app.state = SimpleNamespace()

    log_path = tmp_path / "llm_requests.log"
    log_path.write_text(
        json.dumps(
            {
                "id": "log-exact",
                "timestamp": "2026-06-13T01:02:03+00:00",
                "module": "strategy_spec_runtime_daily_report",
                "template_group": None,
                "template_id": None,
                "status": "success",
                "duration_ms": 123,
                "request_payload": {"periodType": "daily"},
                "response_payload": {"summary": "ok"},
                "error": None,
                "model": "gpt-test",
                "request_id": "spec-runtime-period-report-daily",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(strategy_routes, "resolve_llm_log_path", lambda: log_path)

    response = await strategy_routes.get_llm_log("log-exact", request)

    assert response["id"] == "log-exact"
    assert response["request_payload"] == {"periodType": "daily"}
    assert response["response_payload"] == {"summary": "ok"}


@pytest.mark.asyncio
async def test_list_llm_logs_returns_503_when_lazy_init_fails(monkeypatch) -> None:
    request = MagicMock()
    request.app = MagicMock()
    request.app.state = SimpleNamespace()

    class _BrokenLogStore:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr(strategy_routes, "LlmLogStore", _BrokenLogStore)

    with pytest.raises(HTTPException) as exc:
        await strategy_routes.list_llm_logs(
            request,
            limit=80,
            day=None,
            module=None,
            group=None,
            template_id=None,
        )

    assert exc.value.status_code == 503
    assert exc.value.detail == "LLM log store unavailable"
