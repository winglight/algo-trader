from __future__ import annotations

from datetime import UTC, datetime, timedelta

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


def test_news_repository_keeps_only_recent_week_and_sorts_by_time(tmp_path) -> None:
    storage_path = tmp_path / "news_items.json"
    repository = InMemoryNewsRepository("v0", storage_path=storage_path, retention_days=7)
    now = datetime.now(UTC)
    repository.add_news_items(
        [
            {
                "id": "old-news",
                "source": "Reuters",
                "title": "Old headline",
                "summary": "Old summary",
                "symbols": ["NQ"],
                "sentiment": 0.0,
                "published_at": now - timedelta(days=9),
            },
            {
                "id": "new-news",
                "source": "Reuters",
                "title": "New headline",
                "summary": "New summary",
                "symbols": ["NQ"],
                "sentiment": 0.2,
                "published_at": now - timedelta(hours=2),
            },
            {
                "id": "newest-news",
                "source": "Reuters",
                "title": "Newest headline",
                "summary": "Newest summary",
                "symbols": ["NQ"],
                "sentiment": 0.6,
                "published_at": now,
            },
        ]
    )

    items = repository.list_news(symbol=None, limit=20)

    assert [item.id for item in items] == ["newest-news", "new-news"]


def test_news_repository_dedupes_same_headline_with_different_ids(tmp_path) -> None:
    storage_path = tmp_path / "news_items.json"
    repository = InMemoryNewsRepository("v0", storage_path=storage_path, retention_days=7)
    now = datetime.now(UTC)
    repository.add_news_items(
        [
            {
                "id": "news-a",
                "source": "Reuters",
                "title": "NQ rallies on CPI beat",
                "summary": "first snapshot",
                "symbols": ["NQ"],
                "sentiment": 0.1,
                "published_at": now,
            }
        ]
    )
    repository.add_news_items(
        [
            {
                "id": "news-b",
                "source": "Reuters",
                "title": "NQ rallies on CPI beat",
                "summary": "second snapshot",
                "symbols": ["NQ"],
                "sentiment": 0.3,
                "published_at": now,
            }
        ]
    )

    items = repository.list_news(symbol="NQ", limit=20)
    assert len(items) == 1
    assert items[0].id == "news-b"
    assert items[0].summary == "second snapshot"
