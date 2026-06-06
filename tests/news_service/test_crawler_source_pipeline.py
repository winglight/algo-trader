from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.news_service.application import create_app
from src.news_service.config import load_settings
from src.news_service.dependencies import reset_container_for_tests
from src.news_service.sources.crawler_source import _extract_detail_text


def _reset_news_state() -> None:
    load_settings.cache_clear()
    reset_container_for_tests()


def test_crawler_source_test_pipeline_ingests_records(monkeypatch, tmp_path: Path) -> None:
    list_url = "https://example.com/news"
    detail_url = "https://example.com/news/1"
    sources = [
        {
            "source_id": "crawler-main",
            "type": "web_crawler",
            "enabled": True,
            "params": {
                "list_urls": [list_url],
                "symbols_mapping": {"NASDAQ": ["NQ", "MNQ"]},
                "mock_pages": {
                    list_url: f"<html><body><a href='{detail_url}'>headline</a></body></html>",
                    detail_url: "<html><head><title>NASDAQ futures rally</title></head><body><p>NQ and MNQ move higher.</p></body></html>",
                },
            },
        }
    ]

    monkeypatch.setenv("NEWS_SERVICE_SOURCES_JSON", json.dumps(sources))
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    _reset_news_state()
    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})

    with TestClient(app) as client:
        test_response = client.post(
            "/news-service/news/sources/test",
            json={
                "source_id": "crawler-main",
                "ingest": True,
                "limit": 5,
                "sample_size": 3,
            },
        )
        assert test_response.status_code == 200
        payload = test_response.json()
        assert payload["status"] == "success"
        assert payload["fetched_count"] >= 1
        assert payload["ingested_count"] >= 1
        assert payload["samples"]
        assert "NASDAQ futures rally" in payload["samples"][0]["title"]

        list_response = client.get("/news-service/news", params={"symbol": "NQ", "limit": 20})
        assert list_response.status_code == 200
        news_payload = list_response.json()
        assert news_payload["total"] >= 1

    fetch_log = tmp_path / "news_fetch_requests.log"
    assert fetch_log.exists()
    content = fetch_log.read_text(encoding="utf-8")
    assert detail_url in content

    _reset_news_state()


def test_crawler_source_extracts_publisher_from_rss_title(monkeypatch, tmp_path: Path) -> None:
    list_url = "https://example.com/rss"
    detail_url = "https://example.com/news/1"
    rss_page = """<?xml version="1.0"?>
    <rss><channel>
      <item>
        <title><![CDATA[NQ jumps after CPI surprise - Reuters]]></title>
        <description><![CDATA[NQ moves higher after inflation cools.]]></description>
        <pubDate>Fri, 14 Mar 2026 10:00:00 GMT</pubDate>
        <link>https://example.com/news/1</link>
      </item>
    </channel></rss>
    """
    detail_page = (
        "<html><body><p>NQ futures jumped after CPI data cooled more than expected, "
        "triggering broad risk-on flows across tech futures.</p></body></html>"
    )
    sources = [
        {
            "source_id": "crawler-main",
            "type": "web_crawler",
            "enabled": True,
            "params": {
                "list_urls": [list_url],
                "symbols_mapping": {"NQ": ["NQ"]},
                "mock_pages": {list_url: rss_page, detail_url: detail_page},
            },
        }
    ]
    monkeypatch.setenv("NEWS_SERVICE_SOURCES_JSON", json.dumps(sources))
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    _reset_news_state()
    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})
    with TestClient(app) as client:
        test_response = client.post(
            "/news-service/news/sources/test",
            json={"source_id": "crawler-main", "ingest": True, "limit": 5, "sample_size": 1},
        )
        assert test_response.status_code == 200

        list_response = client.get("/news-service/news", params={"symbol": "NQ", "limit": 20})
        assert list_response.status_code == 200
        payload = list_response.json()
        assert payload["items"]
        first = payload["items"][0]
        assert first["source"] == "Reuters"
        assert "triggering broad risk-on flows" in first["content"]
        assert first["content"] != first["title"]

    _reset_news_state()


def test_crawler_source_extracts_full_detail_text() -> None:
    page = """
    <html><body><article>
      <p>First paragraph has enough detail about NQ futures momentum and market context.</p>
      <p>Second paragraph has additional detail about liquidity, rates, and index breadth.</p>
      <p>Third paragraph has more detail about order flow and intraday volatility changes.</p>
      <p>Fourth paragraph should still be included rather than silently dropped.</p>
      <p>Fifth paragraph should also be included so the crawler stores full article text.</p>
    </article></body></html>
    """

    detail = _extract_detail_text(page)

    assert "First paragraph" in detail
    assert "Fourth paragraph should still be included" in detail
    assert "Fifth paragraph should also be included" in detail


def test_crawler_source_does_not_relabel_unmatched_symbols(monkeypatch, tmp_path: Path) -> None:
    list_url = "https://example.com/rss"
    rss_page = """<?xml version="1.0"?>
    <rss><channel>
      <item>
        <title><![CDATA[NVDA jumps after earnings - Reuters]]></title>
        <description><![CDATA[NVDA rallied after guidance update.]]></description>
        <pubDate>Fri, 14 Mar 2026 10:00:00 GMT</pubDate>
        <link>https://example.com/news/1</link>
      </item>
    </channel></rss>
    """
    sources = [
        {
            "source_id": "crawler-main",
            "type": "web_crawler",
            "enabled": True,
            "params": {
                "list_urls": [list_url],
                "symbols_mapping": {"NVDA": ["NVDA"]},
                "mock_pages": {list_url: rss_page},
            },
        }
    ]
    monkeypatch.setenv("NEWS_SERVICE_SOURCES_JSON", json.dumps(sources))
    monkeypatch.setenv("NEWS_SERVICE_AUTO_CONFIGURE_REDIS", "0")
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    _reset_news_state()

    app = create_app(env={"NEWS_SERVICE_AUTO_CONFIGURE_REDIS": "0"})
    with TestClient(app) as client:
        test_response = client.post(
            "/news-service/news/sources/test",
            json={
                "source_id": "crawler-main",
                "ingest": True,
                "limit": 5,
                "sample_size": 1,
                "params": {"symbols": ["NQ"]},
            },
        )
        assert test_response.status_code == 200
        payload = test_response.json()
        assert payload["fetched_count"] == 0
        assert payload["ingested_count"] == 0

    _reset_news_state()
