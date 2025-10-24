"""Tests for the news ingestor utility."""

from __future__ import annotations

from datetime import UTC, datetime

from src.news_service.background.ingestor import NewsIngestor, RawNewsRecord
from src.news_service.config import IngestionSettings, SourceSettings
from src.news_service.dependencies import InMemoryNewsRepository


def test_ingestor_only_accepts_enabled_sources() -> None:
    repository = InMemoryNewsRepository(default_model_version="v-test")
    repository.clear()

    settings = IngestionSettings(
        cache_path="/tmp/news",
        batch_size=5,
        sources=(
            SourceSettings(name="disabled", enabled=False),
            SourceSettings(name="active", enabled=True),
        ),
    )

    ingestor = NewsIngestor(repository, settings)

    batch = [
        RawNewsRecord(
            source="disabled",
            title="Macro outlook remains mixed",
            summary="Analysts highlight divergence across regions.",
            symbols=["aapl"],
            sentiment=0.2,
            published_at=datetime.now(UTC),
        )
    ]

    rejected = ingestor.ingest_batch("disabled", batch)
    assert rejected == []

    accepted = ingestor.ingest_batch(
        "active",
        [
            RawNewsRecord(
                source="active",
                title="Crypto exchanges report surge in inflows",
                summary="Traders rotate into majors on regulatory clarity.",
                symbols=["btc-usdt"],
                sentiment=0.8,
                published_at=datetime.now(UTC),
            )
        ],
    )

    assert len(accepted) == 1
    stored = repository.list_news(symbol=None, limit=10)
    assert stored[0].source == "active"
    assert stored[0].symbols == ["BTC-USDT"]
