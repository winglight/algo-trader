from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.news_service.application import create_app
from src.news_service.dependencies import (
    InMemoryNewsRepository,
    reset_container_for_tests,
)


def test_list_news_returns_empty_when_repository_empty() -> None:
    reset_container_for_tests()
    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})

    with TestClient(app) as client:
        response = client.get("/news-service/news", params={"symbol": "NQ", "limit": 20})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 0
    assert payload["items"] == []


def test_repository_symbol_filter_matches_micro_contract_aliases() -> None:
    repository = InMemoryNewsRepository(default_model_version="v0")
    repository.add_news_items(
        [
            {
                "id": "item-1",
                "source": "mock-feed",
                "title": "Micro Nasdaq contract reacts to macro data",
                "summary": "MNQ contract moved after macro release",
                "symbols": ["MNQH26"],
                "sentiment": 0.2,
                "published_at": datetime.now(timezone.utc),
            }
        ]
    )

    nq_items = repository.list_news(symbol="NQ", limit=20)
    assert len(nq_items) == 1
    assert nq_items[0].id == "item-1"

    mnq_items = repository.list_news(symbol="MNQ", limit=20)
    assert len(mnq_items) == 1
    assert mnq_items[0].id == "item-1"
