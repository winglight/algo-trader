from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Mapping
from unittest.mock import patch

from src.strategy_studio_service.research_schemas import StudioResearchActionRequest, StudioResearchSettings
from src.strategy_studio_service.research_service import StudioResearchService


class _CapturePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, Mapping[str, Any]]] = []

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        self.messages.append((channel, deepcopy(dict(message))))
        return 1


class _ResearchLlm:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> Any:
        self.calls.append(deepcopy(kwargs))
        return type(
            "Result",
            (),
            {
                "ok": True,
                "json_payload": {
                    "overallScore": 70,
                    "recommendedAction": "watch",
                    "strategySummary": "Trend strategy",
                },
                "error": None,
                "log_id": "llm_log_research",
            },
        )()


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
        self.action: dict[str, Any] | None = None
        self.evaluation: dict[str, Any] | None = None

    async def get_source(self, source_id: str) -> dict[str, Any] | None:
        return deepcopy(self.source) if source_id == self.source["sourceId"] else None

    async def load_settings(self, **_kwargs: Any) -> tuple[StudioResearchSettings, str | None]:
        return StudioResearchSettings(), None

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

    async def latest_evaluation(self, source_id: str) -> dict[str, Any] | None:
        assert source_id == self.source["sourceId"]
        return deepcopy(self.evaluation) if self.evaluation is not None else None

    async def save_evaluation(
        self,
        *,
        evaluation_id: str,
        source_id: str,
        evaluation: Mapping[str, Any],
        llm_log_id: str | None = None,
    ) -> dict[str, Any]:
        assert source_id == self.source["sourceId"]
        self.evaluation = {
            "evaluationId": evaluation_id,
            "sourceId": source_id,
            "llmLogId": llm_log_id,
            **dict(evaluation),
        }
        self.source["processingStatus"] = "evaluated"
        return deepcopy(self.evaluation)

    async def create_action(
        self,
        *,
        action_id: str,
        source_id: str,
        user_id: str,
        action_type: str,
        note: str | None,
        linked_workflow_id: str | None,
        linked_preset_id: str | None,
        linked_strategy_id: str | None,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        assert source_id == self.source["sourceId"]
        self.action = {
            "actionId": action_id,
            "sourceId": source_id,
            "userId": user_id,
            "actionType": action_type,
            "note": note,
            "linkedWorkflowId": linked_workflow_id,
            "linkedPresetId": linked_preset_id,
            "linkedStrategyId": linked_strategy_id,
            "metadata": dict(metadata),
        }
        return deepcopy(self.action)

    async def latest_action(self, source_id: str) -> dict[str, Any] | None:
        assert source_id == self.source["sourceId"]
        return deepcopy(self.action) if self.action is not None else None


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


def test_enqueue_source_evaluation_pushes_queued_source_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_source_evaluation = lambda _source_id: None  # type: ignore[method-assign]

        source = await service.enqueue_source_evaluation("src_realtime")

        queued_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.evaluation.queued"
        ]
        assert source.processing_status == "evaluation_pending"
        assert len(queued_events) == 1
        event = queued_events[0]
        assert event["sourceId"] == "src_realtime"
        assert event["status"] == "queued"
        assert event["source"]["sourceId"] == "src_realtime"
        assert event["source"]["processingStatus"] == "evaluation_pending"

    asyncio.run(scenario())


def test_enqueue_subtitle_generation_pushes_queued_source_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_subtitle_generation = lambda _source_id: None  # type: ignore[method-assign]

        source = await service.enqueue_subtitle_generation("src_realtime")

        queued_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.subtitles.queued"
        ]
        assert source.source["subtitleStatus"] == "queued"
        assert len(queued_events) == 1
        event = queued_events[0]
        assert event["sourceId"] == "src_realtime"
        assert event["status"] == "queued"
        assert event["source"]["sourceId"] == "src_realtime"
        assert event["source"]["source"]["subtitleStatus"] == "queued"

    asyncio.run(scenario())


def test_subtitle_generation_task_pushes_completed_source_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        async def download_subtitle(_command: str, _url: str) -> dict[str, str]:
            return {
                "text": "Hello world.",
                "language": "en",
                "format": "vtt",
            }

        service._download_youtube_subtitle_async = download_subtitle  # type: ignore[method-assign]

        with patch("src.strategy_studio_service.research_service.shutil.which", return_value="/usr/local/bin/yt-dlp"):
            await service._generate_subtitles_task("src_realtime")  # type: ignore[attr-defined]

        completed_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.subtitles.completed"
        ]
        assert len(completed_events) == 1
        event = completed_events[0]
        assert event["status"] == "completed"
        assert event["subtitleLanguage"] == "en"
        assert event["source"]["source"]["subtitleText"] == "Hello world."
        assert event["source"]["source"]["subtitleStatus"] == "completed"

    asyncio.run(scenario())


def test_manual_input_action_updates_source_text_and_media() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        service = StudioResearchService(repository)  # type: ignore[arg-type]

        _, source = await service.apply_action(
            "src_realtime",
            StudioResearchActionRequest(
                actionType="manual_input",
                metadata={
                    "manualInputText": "Use EMA cross.\n![chart](https://example.test/chart.png)",
                    "manualInputMediaUrls": ["data:image/png;base64,AAAA"],
                },
            ),
        )

        assert source.source["description"] == "Use EMA cross.\n![chart](https://example.test/chart.png)"
        assert "manualInputText" not in source.source
        assert source.source["contentFormat"] == "markdown"
        assert source.source["mediaUrls"] == [
            "https://example.test/chart.png",
            "data:image/png;base64,AAAA",
        ]
        assert source.latest_action is not None
        assert source.latest_action["actionType"] == "manual_input"

    asyncio.run(scenario())


def test_evaluate_source_sends_description_and_idea_json_attachment() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["source"]["description"] = "Use EMA cross with volume confirmation."
        llm = _ResearchLlm()
        service = StudioResearchService(repository, llm_service=llm)  # type: ignore[arg-type]

        evaluation = await service.evaluate_source("src_realtime")

        assert evaluation["sourceId"] == "src_realtime"
        assert len(llm.calls) == 1
        variables = llm.calls[0]["variables"]
        assert variables["ideaDescription"] == "Use EMA cross with volume confirmation."
        assert "source" not in variables
        assert variables["attachment_context_hint"].startswith("idea.json contains")
        assert variables["files"][0]["name"] == "idea.json"
        assert variables["files"][0]["mime_type"] == "application/json"
        assert len(variables["files"]) == 1
        assert '"description": "Use EMA cross with volume confirmation."' in variables["files"][0]["content"]
        assert '"rawContentHash"' not in variables["files"][0]["content"]

    asyncio.run(scenario())


def test_manual_input_action_saves_pinescript_without_displaying_as_description() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        service = StudioResearchService(repository)  # type: ignore[arg-type]
        pinescript = "//@version=5\nindicator(\"EMA\")\nplot(ta.ema(close, 20))"

        _, source = await service.apply_action(
            "src_realtime",
            StudioResearchActionRequest(
                actionType="manual_input",
                metadata={"pinescript": pinescript},
            ),
        )

        assert source.source["pinescript"] == pinescript
        assert "pinescript" not in str(source.source.get("description", ""))
        assert source.latest_action is not None
        assert source.latest_action["metadata"]["pinescript"] == pinescript

    asyncio.run(scenario())


def test_evaluate_source_sends_pinescript_attachment_when_present() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["source"]["description"] = "EMA trend filter."
        repository.source["source"]["pinescript"] = "//@version=5\nindicator(\"EMA\")"
        llm = _ResearchLlm()
        service = StudioResearchService(repository, llm_service=llm)  # type: ignore[arg-type]

        await service.evaluate_source("src_realtime")

        files = llm.calls[0]["variables"]["files"]
        assert [item["name"] for item in files] == ["idea.json", "pinescript.pine"]
        assert files[1]["mime_type"] == "text/plain"
        assert files[1]["content"] == "//@version=5\nindicator(\"EMA\")"
        assert "pinescript.pine" in llm.calls[0]["variables"]["attachment_context_hint"]

    asyncio.run(scenario())


def test_evaluate_source_sends_subtitle_attachment_when_present() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["source"]["description"] = "Video indicator idea."
        repository.source["source"]["subtitleText"] = "This indicator combines trend and volume confirmation."
        llm = _ResearchLlm()
        service = StudioResearchService(repository, llm_service=llm)  # type: ignore[arg-type]

        await service.evaluate_source("src_realtime")

        files = llm.calls[0]["variables"]["files"]
        assert [item["name"] for item in files] == ["idea.json", "subtitle.txt"]
        assert files[1]["mime_type"] == "text/plain"
        assert files[1]["content"] == "This indicator combines trend and volume confirmation."
        assert "subtitle.txt" in llm.calls[0]["variables"]["attachment_context_hint"]
        assert "subtitleText" not in files[0]["content"]

    asyncio.run(scenario())


def test_manual_input_action_can_save_ai_evaluation_without_text() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        service = StudioResearchService(repository)  # type: ignore[arg-type]

        _, source = await service.apply_action(
            "src_realtime",
            StudioResearchActionRequest(
                actionType="manual_input",
                metadata={
                    "manualEvaluation": {
                        "recommendedAction": "watch",
                        "overallScore": 72,
                        "keyLogic": ["trend filter"],
                    },
                },
            ),
        )

        assert source.source.get("manualInputText") is None
        assert source.latest_evaluation is not None
        assert source.latest_evaluation["recommendedAction"] == "watch"
        assert source.latest_evaluation["overallScore"] == 72.0
        assert source.latest_action is not None
        assert source.latest_action["metadata"]["manualEvaluation"]["recommendedAction"] == "watch"

    asyncio.run(scenario())


def test_url_only_tradingview_source_uses_targeted_evaluation_prompt() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    source = {
        "sourceId": "src_tv",
        "sourceType": "tradingview",
        "title": "SMC Indicator",
        "url": "https://www.tradingview.com/script/abc-SMC-Indicator/",
        "source": {"description": "SMC Indicator", "contentUrl": "https://www.tradingview.com/script/abc-SMC-Indicator/"},
    }

    payload = service._evaluation_source_payload(source)  # type: ignore[attr-defined]

    assert payload["description"] == "你分析一下这个指标是否有效并评估价值：https://www.tradingview.com/script/abc-SMC-Indicator/"
    assert payload["url"] == "https://www.tradingview.com/script/abc-SMC-Indicator/"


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


def test_tradingview_direct_crawl_uses_url_only_candidate_for_known_render_errors() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    def fail_render(_source_type: str, _url: str) -> dict[str, Any]:
        raise RuntimeError("TradingView returned a help/not-found page instead of the requested idea page")

    service._fetch_rendered_url_candidate = fail_render  # type: ignore[method-assign]

    candidate = service._fetch_direct_url_candidate(  # type: ignore[attr-defined]
        "tradingview",
        "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/#chart-view-comment-form",
    )

    assert candidate["url"] == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
    assert candidate["title"] == "bAznNgaR SMC Confluence EMA 9 15 Fib 0 5"
    assert candidate["summary"] == candidate["title"]
    assert candidate["text_source"] == "url_only"
    assert "URL-only" in candidate["crawl_message"]


def test_tradingview_direct_crawl_keeps_unexpected_render_errors_fatal() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    def fail_render(_source_type: str, _url: str) -> dict[str, Any]:
        raise RuntimeError("unexpected browser crash")

    service._fetch_rendered_url_candidate = fail_render  # type: ignore[method-assign]

    try:
        service._fetch_direct_url_candidate(  # type: ignore[attr-defined]
            "tradingview",
            "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        )
    except RuntimeError as exc:
        assert str(exc) == "unexpected browser crash"
    else:  # pragma: no cover - assertion helper
        raise AssertionError("unexpected TradingView render errors must remain fatal")


def test_youtube_subtitle_download_uses_ytdlp_auto_subtitle_command() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    args = service._youtube_subtitle_args(  # type: ignore[attr-defined]
        "yt-dlp",
        "/tmp/subtitle",
        "https://www.youtube.com/watch?v=abc",
    )

    assert args[0] == "yt-dlp"
    assert "--cookies-from-browser" not in args
    assert "--ignore-no-formats-error" in args
    assert "--write-auto-subs" in args
    assert args[args.index("--sub-langs") + 1] == "en.*,zh.*,zh-Hans,zh-Hant"
    assert args[args.index("--sub-format") + 1] == "srt/vtt/best"


def test_clean_subtitle_text_removes_timestamps_and_restores_sentences() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    text = """WEBVTT

00:00:00.000 --> 00:00:01.000
This is a
complete sentence.

2
00:00:01,000 --> 00:00:03,000
This is a
complete sentence.
Next line should
stay connected until the sentence ends!
"""

    cleaned = service._clean_subtitle_text(text)  # type: ignore[attr-defined]

    assert "-->" not in cleaned
    assert "00:00" not in cleaned
    assert "This is a complete sentence." in cleaned
    assert "Next line should stay connected until the sentence ends!" in cleaned
