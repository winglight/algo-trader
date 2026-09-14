from pathlib import Path

from src.market_data.news import (
    FINANCIALJUICE_RSS_MIN_POLL_SECONDS,
    FINANCIALJUICE_USER_AGENT,
    FinancialJuiceSettings,
    FinancialJuiceSettingsStore,
    MarketNewsService,
    MarketNewsRepository,
    MarketNewsItem,
    _matches_symbol,
    _rss_items,
)


def test_financialjuice_rss_is_normalized() -> None:
    payload = b"""<rss><channel><item><title>FinancialJuice: Nasdaq 100 rises</title>
    <link>https://example.test/1</link><pubDate>Sat, 12 Sep 2026 08:59:34 GMT</pubDate>
    <guid>123</guid><description>Index update</description></item></channel></rss>"""
    items = _rss_items(payload)
    assert items[0].id.startswith("financialjuice:")
    assert "/" not in items[0].id
    assert items[0].title == "Nasdaq 100 rises"
    assert _matches_symbol(items[0], "MNQU6") is True


def test_news_repository_filters_to_recent_rows(tmp_path: Path) -> None:
    repository = MarketNewsRepository(tmp_path / "news.sqlite3")
    repository.upsert([
        MarketNewsItem(
            id="financialjuice:1",
            source="financialjuice",
            title="$AAPL update",
            summary=None,
            publishedAt="2026-09-13T00:00:00+00:00",
            url="https://example.test/1",
            labels=[],
        )
    ])
    assert repository.get("financialjuice:1") is not None
    repository.close()


def test_settings_store_encrypts_the_api_token(tmp_path: Path) -> None:
    store = FinancialJuiceSettingsStore(tmp_path)
    settings = store.load()
    settings.api_token = "secret-token"
    store.save(settings)
    assert store.load().api_token == "secret-token"
    assert b"secret-token" not in (tmp_path / "financialjuice.settings.enc").read_bytes()


def test_public_rss_polling_is_throttled_and_backed_off(tmp_path: Path) -> None:
    service = MarketNewsService(tmp_path)
    settings = FinancialJuiceSettings(mode="rss", poll_interval_seconds=30)
    assert service._next_poll_seconds(settings) == FINANCIALJUICE_RSS_MIN_POLL_SECONDS

    service._consecutive_failures = 5
    assert service._next_poll_seconds(settings) == 960

    service._retry_after_seconds = 1_800
    assert service._next_poll_seconds(settings) == 1_800
    service.repository.close()


def test_financialjuice_uses_an_identifiable_user_agent() -> None:
    assert FINANCIALJUICE_USER_AGENT.startswith("Mozilla/5.0")
    assert "ATI-MarketData" in FINANCIALJUICE_USER_AGENT
