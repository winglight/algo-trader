from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.news_service.application import create_app
from src.news_service.config import load_settings
from src.news_service.dependencies import reset_container_for_tests


def _reset_news_state() -> None:
    load_settings.cache_clear()
    reset_container_for_tests()


def test_ib_source_test_returns_diagnostics_and_writes_fetch_log(monkeypatch, tmp_path: Path) -> None:
    sources = [
        {
            "source_id": "ib-primary",
            "type": "ib",
            "enabled": True,
            "params": {
                "symbols": ["NQ"],
                "providers": ["BRFG"],
                "symbol_conids": {"NQ": 12345},
            },
        }
    ]
    monkeypatch.setenv("NEWS_SERVICE_SOURCES_JSON", json.dumps(sources))
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    _reset_news_state()

    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})

    with TestClient(app) as client:
        response = client.post(
            "/news-service/news/sources/test",
            json={
                "source_id": "ib-primary",
                "params": {
                    "symbols": ["NQ"],
                    "providers": ["BRFG"],
                    "simulate_empty": True,
                    "empty_reason": "permission_or_no_data",
                },
                "limit": 3,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_id"] == "ib-primary"
    assert payload["status"] == "empty"
    assert payload["fetched_count"] == 0
    assert payload["diagnostics"]["providers"] == ["BRFG"]
    assert payload["diagnostics"]["contracts"][0]["con_id"] == 12345
    assert payload["diagnostics"]["empty_reason"] == "permission_or_no_data"
    assert payload["runtime_status"]["total_runs"] >= 1
    assert payload["runtime_status"]["empty_runs"] >= 1

    fetch_log = tmp_path / "news_fetch_requests.log"
    assert fetch_log.exists()
    content = fetch_log.read_text(encoding="utf-8")
    assert '"source_id": "ib-primary"' in content

    _reset_news_state()
