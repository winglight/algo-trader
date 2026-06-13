from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Mapping

from src.strategy_studio_service.research_service import StudioResearchService


class _CapturePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, Mapping[str, Any]]] = []

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        self.messages.append((channel, deepcopy(dict(message))))
        return 1


class _ResearchRepository:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        now_text = now.isoformat()
        self.source: dict[str, Any] = {
            "sourceId": "src_realtime",
            "sourceType": "youtube",
            "title": "watch",
            "url": "https://www.youtube.com/watch?v=example",
            "author": None,
            "publishedAt": None,
            "collectedAt": now_text,
            "rawContentHash": "hash",
            "symbolsMentioned": [],
            "timeframesMentioned": [],
            "hasCode": False,
            "publicCode": False,
            "rightsStatus": "public_summary",
            "processingStatus": "crawl_pending",
            "duplicateOfSourceId": None,
            "source": {
                "contentUrl": "https://www.youtube.com/watch?v=example",
                "crawlRunId": "crawl_realtime",
            },
        }
        self.run: dict[str, Any] = {
            "runId": "crawl_realtime",
            "status": "running",
            "startedAt": now,
            "finishedAt": None,
            "sourcesRequested": ["crawl"],
            "totalFound": 1,
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": [
                {
                    "sourceType": "youtube",
                    "url": self.source["url"],
                    "title": "watch",
                    "textSummary": None,
                    "sourceId": self.source["sourceId"],
                    "status": "queued",
                    "error": None,
                }
            ],
            "logs": ["queued 1 URL crawl jobs"],
        }

    async def get_source(self, source_id: str) -> dict[str, Any] | None:
        return deepcopy(self.source) if source_id == self.source["sourceId"] else None

    async def update_source_status(self, source_id: str, status: str) -> None:
        assert source_id == self.source["sourceId"]
        self.source["processingStatus"] = status

    async def update_source_payload(
        self,
        source_id: str,
        *,
        source: Mapping[str, Any],
        title: str | None = None,
        raw_content_hash: str | None = None,
    ) -> dict[str, Any] | None:
        assert source_id == self.source["sourceId"]
        if title is not None:
            self.source["title"] = title
        if raw_content_hash is not None:
            self.source["rawContentHash"] = raw_content_hash
        self.source["source"] = dict(source)
        return deepcopy(self.source)

    async def get_collect_run(self, run_id: str) -> dict[str, Any] | None:
        return deepcopy(self.run) if run_id == self.run["runId"] else None

    async def save_collect_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.run = deepcopy(dict(payload))
        return deepcopy(self.run)

    async def latest_evaluation(self, source_id: str) -> None:
        assert source_id == self.source["sourceId"]
        return None

    async def latest_action(self, source_id: str) -> None:
        assert source_id == self.source["sourceId"]
        return None


def test_crawl_failure_pushes_run_and_source_snapshots() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]

        def fail_fetch(_source_type: str, _url: str) -> dict[str, Any]:
            raise RuntimeError("render timeout")

        service._fetch_direct_url_candidate = fail_fetch  # type: ignore[method-assign]

        await service._crawl_source_task("src_realtime", crawl_run_id="crawl_realtime")

        failed_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.crawl.failed"
        ]
        assert len(failed_events) == 1
        event = failed_events[0]
        assert event["run"]["runId"] == "crawl_realtime"
        assert event["run"]["status"] == "completed_with_errors"
        assert event["run"]["items"][0]["status"] == "failed"
        assert event["source"]["sourceId"] == "src_realtime"
        assert event["source"]["processingStatus"] == "crawl_failed"
        assert event["source"]["source"]["crawlError"] == "render timeout"

    asyncio.run(scenario())


def test_enqueue_source_crawl_pushes_queued_run_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_source_crawl = lambda _source_id, _run_id=None: None  # type: ignore[method-assign]

        source = await service.enqueue_source_crawl("src_realtime")

        queued_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.crawl.queued"
        ]
        assert len(queued_events) == 1
        event = queued_events[0]
        assert event["runId"] == source.source["crawlRunId"]
        assert event["run"]["runId"] == source.source["crawlRunId"]
        assert event["run"]["items"][0]["status"] == "queued"
        assert event["source"]["sourceId"] == "src_realtime"
        assert event["source"]["processingStatus"] == "crawl_pending"

    asyncio.run(scenario())


def test_tradingview_collect_parser_accepts_absolute_script_links() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    html = """
    <a href="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/">
      SMC Confluence + EMA 9/15 + Fib 0.5
    </a>
    <a href="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/#chart-view-comment-form">
      12 comments
    </a>
    <a href="https://www.tradingview.com/chart/SPY/x/">
      chart link
    </a>
    """

    candidates = service._parse_html_candidates(  # type: ignore[attr-defined]
        "tradingview",
        "https://www.tradingview.com/scripts/?script_type=indicators",
        html,
        10,
    )

    assert candidates == [
        {
            "title": "SMC Confluence + EMA 9/15 + Fib 0.5",
            "url": "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
            "summary": "SMC Confluence + EMA 9/15 + Fib 0.5",
            "published_at": None,
            "author": None,
            "media_urls": [],
        }
    ]
