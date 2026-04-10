from __future__ import annotations

from datetime import UTC, datetime

from src.news_service.background.ingestor import NewsIngestor
from src.news_service.config import IngestionSettings, SourceSettings
from src.news_service.dependencies import InMemoryNewsRepository


def test_ingestor_converts_naive_publish_time_from_new_york_to_utc() -> None:
    repository = InMemoryNewsRepository("v0")
    ingestor = NewsIngestor(
        repository,
        IngestionSettings(
            sources=(
                SourceSettings(source_id="manual", enabled=True),
            ),
        ),
    )

    ingestor.ingest_batch(
        "manual",
        [
            {
                "id": "news-1",
                "source": "manual",
                "title": "NQ reacts to CPI",
                "summary": "CPI surprise moves Nasdaq futures.",
                "symbols": ["NQ"],
                "sentiment": 0.1,
                "published_at": "2026-04-10T09:30:00",
            }
        ],
    )

    items = repository.list_news(symbol="NQ", limit=10)

    assert len(items) == 1
    assert items[0].published_at == datetime(2026, 4, 10, 13, 30, tzinfo=UTC)
