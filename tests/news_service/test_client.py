from datetime import UTC, datetime, timedelta
from typing import Sequence

from src.news_service.client import NewsImpactClient
from src.news_service.schemas import NewsItem


class _StubRepository:
    def __init__(self, items: Sequence[NewsItem]) -> None:
        self._items = tuple(items)

    def iter_news(self) -> Sequence[NewsItem]:
        return self._items


def _news_item(
    *,
    id: str,
    title: str,
    summary: str,
    symbols: list[str],
    sentiment: float,
    published_at: datetime,
    source: str = "test",
) -> NewsItem:
    return NewsItem(
        id=id,
        source=source,
        title=title,
        summary=summary,
        symbols=symbols,
        sentiment=sentiment,
        published_at=published_at,
    )


def test_sentiment_threshold_triggers_flag() -> None:
    now = datetime.now(UTC)
    repo = _StubRepository(
        [
            _news_item(
                id="1",
                title="Bullish earnings",
                summary="Company beats expectations",
                symbols=["ES"],
                sentiment=0.85,
                published_at=now - timedelta(minutes=5),
            )
        ]
    )
    client = NewsImpactClient(repo, sentiment_threshold=0.7, lookback_minutes=30)
    flags = client.get_high_impact_flags(symbol="ES", now=now)
    assert len(flags) == 1
    flag = flags[0]
    assert flag.symbol == "ES"
    assert flag.scheduled_event == "earnings"
    assert flag.impact_score >= 0.85


def test_scheduled_event_detected_without_sentiment_spike() -> None:
    now = datetime.now(UTC)
    repo = _StubRepository(
        [
            _news_item(
                id="2",
                title="Federal Reserve press conference announced",
                summary="Upcoming FOMC press conference",
                symbols=[],
                sentiment=0.1,
                published_at=now - timedelta(minutes=10),
            )
        ]
    )
    client = NewsImpactClient(repo, sentiment_threshold=0.7, lookback_minutes=60)
    flags = client.get_high_impact_flags(now=now)
    assert len(flags) == 1
    flag = flags[0]
    assert flag.is_global
    assert flag.scheduled_event == "fomc"
    assert "event:" in flag.trigger


def test_old_news_filtered_by_lookback() -> None:
    now = datetime.now(UTC)
    repo = _StubRepository(
        [
            _news_item(
                id="3",
                title="Historic move",
                summary="This happened last week",
                symbols=["ES"],
                sentiment=-0.9,
                published_at=now - timedelta(hours=2),
            )
        ]
    )
    client = NewsImpactClient(repo, sentiment_threshold=0.7, lookback_minutes=30)
    flags = client.get_high_impact_flags(now=now)
    assert not flags
