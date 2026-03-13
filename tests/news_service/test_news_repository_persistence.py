from __future__ import annotations

from datetime import UTC, datetime

from src.news_service.dependencies import InMemoryNewsRepository


def test_news_repository_persists_items_to_disk(tmp_path) -> None:
    storage_path = tmp_path / "news_items.json"
    repository = InMemoryNewsRepository("v0", storage_path=storage_path)
    repository.add_news_items(
        [
            {
                "id": "news-1",
                "source": "test",
                "title": "NQ rallies on CPI beat",
                "summary": "Nasdaq futures moved higher after CPI data beat expectations.",
                "symbols": ["NQ"],
                "sentiment": 0.25,
                "published_at": datetime.now(UTC),
            }
        ]
    )

    restored = InMemoryNewsRepository("v0", storage_path=storage_path)
    items = restored.list_news(symbol="NQ", limit=20)

    assert len(items) == 1
    assert items[0].title == "NQ rallies on CPI beat"
    assert items[0].symbols == ["NQ"]
