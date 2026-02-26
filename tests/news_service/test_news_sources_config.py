from __future__ import annotations

import json

from fastapi.testclient import TestClient

from src.news_service.application import create_app
from src.news_service.config import load_settings
from src.news_service.dependencies import reset_container_for_tests


def _reset_news_state() -> None:
    load_settings.cache_clear()
    reset_container_for_tests()


def test_sources_list_and_update_roundtrip(monkeypatch) -> None:
    sources = [
        {
            "source_id": "ib-primary",
            "type": "ib",
            "enabled": True,
            "schedule": {"interval_seconds": 300},
            "params": {"symbols": ["NQ"], "providers": ["BRFG"]},
        },
        {
            "source_id": "crawler-main",
            "type": "web_crawler",
            "enabled": False,
            "schedule": {"interval_seconds": 900},
            "params": {"list_urls": ["https://example.com/news"]},
        },
    ]

    monkeypatch.setenv("NEWS_SERVICE_SOURCES_JSON", json.dumps(sources))
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    _reset_news_state()

    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})

    with TestClient(app) as client:
        response = client.get("/news-service/news/sources")
        assert response.status_code == 200
        payload = response.json()
        assert len(payload["sources"]) == 2
        assert payload["sources"][0]["source_id"] == "ib-primary"
        assert "runtime_status" in payload["sources"][0]

        update_payload = {
            "sources": [
                {
                    **payload["sources"][0],
                    "enabled": False,
                    "schedule": {"interval_seconds": 600},
                },
                {
                    **payload["sources"][1],
                    "enabled": True,
                },
            ]
        }
        updated = client.put("/news-service/news/sources", json=update_payload)
        assert updated.status_code == 200
        updated_payload = updated.json()
        assert updated_payload["sources"][0]["enabled"] is False
        assert updated_payload["sources"][0]["schedule"]["interval_seconds"] == 600
        assert updated_payload["sources"][1]["enabled"] is True

    _reset_news_state()
