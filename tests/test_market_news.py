from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.broker.dto import BrokerHistoricalNewsItem, BrokerNewsProvider
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerError
from src.market_data import financialjuice
from src.market_data.routes import include_routes as include_market_data_routes
from src.server.market_data import MarketDataServiceClient
from src.server.routes import market as market_gateway


@pytest.fixture
def news_gateway(monkeypatch):
    async def qualify(contract):
        return {"conId": 42, "localSymbol": "QQQ"} if contract.symbol == "QQQ" else {}

    broker = SimpleNamespace(
        request_news_providers=AsyncMock(return_value=[BrokerNewsProvider("DJ-N", "Dow Jones")]),
        qualify_contract=AsyncMock(side_effect=qualify),
        request_historical_news=AsyncMock(return_value=[]),
    )
    upstream = FastAPI()
    include_market_data_routes(upstream)
    upstream.state.market_data_service = SimpleNamespace(
        _ensure_ib_client=AsyncMock(return_value=broker),
        _contract_factory=SimpleNamespace(build=lambda params: SimpleNamespace(contract=params)),
    )
    gateway = FastAPI()
    gateway.include_router(market_gateway.router)
    gateway.state.market_data_client = MarketDataServiceClient(
        "http://market-data", transport=httpx.ASGITransport(app=upstream), retry_attempts=0,
    )
    monkeypatch.setattr(market_gateway, "require_service_license", lambda *args, **kwargs: None)
    return gateway, broker


def test_news_gateway_requires_authentication_and_returns_recent_headlines(news_gateway):
    gateway, broker = news_gateway
    now = datetime.now(UTC)
    recent = BrokerHistoricalNewsItem("recent", "DJ-N", now - timedelta(hours=1), "{tag} Recent title")
    broker.request_historical_news.return_value = [
        BrokerHistoricalNewsItem("older", "DJ-N", now - timedelta(hours=2), "Older title"),
        recent,
        recent,
        BrokerHistoricalNewsItem("stale", "DJ-N", now - timedelta(hours=25), "Stale title"),
    ]
    with TestClient(gateway) as client:
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 401
        broker.request_news_providers.assert_not_awaited()
        gateway.state.auth_optional = True
        response = client.get("/market/news/historical?symbol=mnq")
    assert response.status_code == 200
    payload = response.json()
    assert payload["symbol"] == "MNQ"
    assert [item["title"] for item in payload["items"]] == ["Recent title", "Older title"]
    assert payload["items"][0]["contract_symbol"] == "QQQ"
    request = broker.request_historical_news.await_args.args[0]
    assert request.contract_id == 42
    assert request.provider_codes == ("DJ-N",)
    assert request.end_at - request.start_at == timedelta(hours=24)


def test_news_gateway_distinguishes_empty_unsupported_and_unavailable(news_gateway):
    gateway, broker = news_gateway
    gateway.state.auth_optional = True
    with TestClient(gateway) as client:
        response = client.get("/market/news/historical?symbol=MNQ")
        assert response.status_code == 200
        assert response.json()["items"] == []
        broker.request_historical_news.side_effect = BrokerError("feed unreachable")
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 503
        broker.request_news_providers.side_effect = BrokerCapabilityError("unsupported")
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 501


@pytest.mark.parametrize(("path", "message"), [
    ("/market/ticker/latest?symbol=MNQ&include_session=true", "Latest ticker is temporarily unavailable"),
    ("/market/news?symbol=MNQ&include_context=true", "Market news is temporarily unavailable"),
    ("/market/indicators/snapshot?symbol=MNQ&timeframe=5m", "Market indicators are temporarily unavailable"),
])
@pytest.mark.parametrize(("upstream_status", "expected"), [(200, 502), (500, 502), (503, 503)])
def test_chart_reads_treat_invalid_or_unavailable_upstream_as_gateway_errors(
    news_gateway, path, message, upstream_status, expected,
):
    gateway, _ = news_gateway
    gateway.state.auth_optional = True
    gateway.state.market_data_client = MarketDataServiceClient(
        "http://market-data",
        transport=httpx.MockTransport(lambda _: httpx.Response(upstream_status, text="private upstream detail")),
        retry_attempts=0,
    )
    with TestClient(gateway) as client:
        response = client.get(path)
        assert response.status_code == expected
        assert response.json() == {"detail": message}


def test_indicator_snapshot_returns_controlled_error_when_market_data_times_out(news_gateway):
    gateway, _ = news_gateway
    gateway.state.auth_optional = True

    def timeout(request):
        raise httpx.ReadTimeout("private upstream detail", request=request)

    gateway.state.market_data_client = MarketDataServiceClient(
        "http://market-data", transport=httpx.MockTransport(timeout), retry_attempts=0,
    )
    with TestClient(gateway, raise_server_exceptions=False) as client:
        response = client.get("/market/indicators/snapshot?symbol=MNQ&timeframe=5m")
    assert response.status_code == 503
    assert response.json() == {"detail": "Market indicators are temporarily unavailable"}


@pytest.fixture
def financialjuice_feed(monkeypatch):
    requests = []
    responses = []

    def respond(request):
        requests.append(request)
        return responses.pop(0)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(financialjuice, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
        HTTPError=httpx.HTTPError,
    ))
    return requests, responses


def test_chart_news_prefers_symbol_matches_and_labels_market_fallback(news_gateway, financialjuice_feed):
    gateway, broker = news_gateway
    requests, responses = financialjuice_feed
    now = datetime.now(UTC)
    entries = [
        ("nasdaq", "FinancialJuice: Nasdaq 100 rises", 2),
        ("rates", "Treasury yields rise", 1),
        ("nasdaq", "Nasdaq 100 rises", 2),
        ("stale", "Nasdaq 100 falls", 25),
    ]
    items = "".join(
        f"<item><guid>{key}</guid><title>{title}</title>"
        f"<pubDate>{format_datetime(now - timedelta(hours=age))}</pubDate></item>"
        for key, title, age in entries
    )
    feed = f'<rss version="2.0"><channel>{items}</channel></rss>'
    responses.append(httpx.Response(200, text=feed))

    with TestClient(gateway) as client:
        assert client.get("/market/news?symbol=MNQ").status_code == 401
        assert not requests
        gateway.state.auth_optional = True
        matched = client.get("/market/news?symbol=mnqz6")
        fallback = client.get("/market/news?symbol=AAPL&limit=1")

    assert matched.status_code == fallback.status_code == 200
    assert matched.json()["scope"] == "symbol"
    assert [item["title"] for item in matched.json()["items"]] == ["Nasdaq 100 rises"]
    assert matched.json()["items"][0]["source"] == "FinancialJuice"
    assert fallback.json()["scope"] == "market"
    assert [item["title"] for item in fallback.json()["items"]] == ["Treasury yields rise"]
    assert [str(request.url) for request in requests] == [financialjuice.FINANCIALJUICE_RSS_URL]
    broker.request_news_providers.assert_not_awaited()


def test_chart_news_mixes_ticker_market_and_sector_in_one_deduplicated_list(news_gateway, financialjuice_feed):
    gateway, _ = news_gateway
    gateway.state.auth_optional = True
    requests, responses = financialjuice_feed
    now = datetime.now(UTC)
    entries = [
        ("index", "Nasdaq 100 rises", 5),
        ("index", "Nasdaq 100 rises", 5),
        ("ticker", "QQQ set to gain", 6),
        ("market", "Wall Street stocks rally", 10),
        ("sector", "Semiconductor stocks advance", 20),
        ("other", "Crude oil futures climb", 1),
    ]
    items = "".join(
        f"<item><guid>{key}</guid><title>{title}</title>"
        f"<pubDate>{format_datetime(now - timedelta(minutes=age))}</pubDate></item>"
        for key, title, age in entries
    )
    responses.append(httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>"))
    with TestClient(gateway) as client:
        mixed = client.get("/market/news?symbol=MNQ&include_context=true&limit=3").json()
        broader = client.get("/market/news?symbol=AAPL&include_context=true&limit=3").json()

    assert mixed["scope"] == "mixed"
    assert [(item["title"], item["topic"]) for item in mixed["items"]] == [
        ("Nasdaq 100 rises", "symbol"),
        ("Wall Street stocks rally", "market"),
        ("Semiconductor stocks advance", "sector"),
    ]
    assert len({item["article_id"] for item in broader["items"]}) == 3
    assert {item["topic"] for item in broader["items"]} == {"market", "sector"}
    assert len(requests) == 1


def test_chart_news_distinguishes_empty_feed_from_provider_failure(
    news_gateway, financialjuice_feed, monkeypatch,
):
    gateway, _ = news_gateway
    gateway.state.auth_optional = True
    _, responses = financialjuice_feed
    now = 100.0
    monkeypatch.setattr(financialjuice, "monotonic", lambda: now)
    responses.extend([
        httpx.Response(200, text="<rss><channel /></rss>"),
        httpx.Response(200, text="<html>Unavailable</html>"),
        httpx.Response(429),
    ])
    with TestClient(gateway) as client:
        empty = client.get("/market/news?symbol=MNQ")
        assert empty.status_code == 200
        assert empty.json() == {"scope": "market", "items": []}
        now += 61.0
        assert client.get("/market/news?symbol=MNQ").status_code == 503
        assert client.get("/market/news?symbol=MNQ").status_code == 503


def test_news_details_are_authenticated_on_demand_and_keep_feed_html_inert(news_gateway, financialjuice_feed):
    gateway, broker = news_gateway
    requests, responses = financialjuice_feed
    date = format_datetime(datetime.now(UTC) - timedelta(minutes=5))
    responses.append(httpx.Response(200, text=f'''<rss><channel><item>
        <guid>detail-fixture</guid><title>FinancialJuice: Nasdaq 100 rises</title>
        <pubDate>{date}</pubDate><link>https://www.financialjuice.com/news/fixture</link>
        <description><![CDATA[<p>First paragraph &amp; context.</p><p>Second paragraph.</p>
        <script>untrustedScript()</script><img src="https://invalid.test/tracker" onerror="bad()">]]></description>
        </item></channel></rss>'''))
    with TestClient(gateway) as client:
        assert client.get('/market/news/articles/' + 'a' * 24).status_code == 401
        assert not requests
        gateway.state.auth_optional = True
        listing = client.get('/market/news?symbol=MNQ').json()
        headline = listing['items'][0]
        assert set(headline) == {'article_id', 'title', 'published_at', 'source'}
        detail_url = '/market/news/articles/' + headline['article_id']
        article = client.get(detail_url)
        assert article.status_code == 200
        assert article.json() == {**headline, 'content': 'First paragraph & context.\nSecond paragraph.',
                                  'source_url': 'https://www.financialjuice.com/news/fixture'}
        assert client.get('/market/news/articles/' + '0' * 24).status_code == 404
        assert client.get('/market/news/articles/invalid').status_code == 404
        assert len(requests) == 1
        broker.request_news_providers.assert_not_awaited()
