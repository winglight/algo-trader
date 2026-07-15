from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
import threading
from typing import Any, Mapping
from unittest.mock import patch
from types import SimpleNamespace

from src.strategy_studio_service.research_schemas import (
    StudioResearchActionRequest,
    StudioResearchCollectRunSummary,
    StudioResearchGenerateWorkflowRequest,
    StudioResearchInputRequest,
    StudioResearchSettings,
)
from src.strategy_studio_service.research_service import (
    PlaywrightTimeoutError,
    ResearchEvaluationError,
    StudioResearchService,
    _batch_run_summary_payload,
    _collect_run_response_payload,
)
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine


class _CapturePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, Mapping[str, Any]]] = []

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        self.messages.append((channel, deepcopy(dict(message))))
        return 1


class _CaptureNotification:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    async def push(self, message: str, **kwargs: Any) -> Any:
        item = {
            "id": f"ntf_{len(self.items) + 1}",
            "message": message,
            **deepcopy(kwargs),
        }
        self.items.append(item)
        return SimpleNamespace(to_dict=lambda: deepcopy(item))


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


class _ArrayResearchLlm(_ResearchLlm):
    async def run(self, **kwargs: Any) -> Any:
        self.calls.append(deepcopy(kwargs))
        return type(
            "Result",
            (),
            {
                "ok": True,
                "text": '["key logic only"]',
                "json_payload": ["key logic only"],
                "error": None,
                "log_id": "llm_log_array",
            },
        )()


class _WorkflowResearchLlm(_ResearchLlm):
    async def run(self, **kwargs: Any) -> Any:
        self.calls.append(deepcopy(kwargs))
        workflow_id = kwargs["variables"]["workflowId"]
        return type(
            "Result",
            (),
            {
                "ok": True,
                "json_payload": {
                    "workflow": _vector_workflow_payload(workflow_id),
                },
                "error": None,
                "log_id": "llm_log_workflow",
            },
        )()


def test_research_vectorization_guard_rejects_signal_rule_engine_without_dsl() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-research-old-signal",
            "name": "Old Signal",
            "outputNodeId": "signals",
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {"strategyType": "legacy_only", "logic": "close crosses above hma"},
                },
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
        }
    )

    errors = StudioResearchService._workflow_vectorization_errors(workflow)

    assert any("decision.signal_rule_engine DSL invalid" in item and "config.version" in item for item in errors)


def test_research_vectorization_guard_accepts_machine_executable_dsl() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-research-dsl-signal",
            "name": "DSL Signal",
            "outputNodeId": "signals",
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "direction": "long_only",
                        "combine": "all",
                        "entryRules": [
                            {
                                "id": "close_above_hma",
                                "left": {"type": "bar", "field": "close"},
                                "operator": "gt",
                                "right": {"type": "feature", "ref": "hma"},
                            }
                        ],
                        "exitRules": [],
                    },
                },
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
        }
    )

    assert StudioResearchService._workflow_vectorization_errors(workflow) == []


def test_collect_run_response_payload_strips_legacy_scope_fields() -> None:
    payload = _collect_run_response_payload({
        "runId": "collect_test",
        "taskType": "subtitles",
        "tenantId": "tenant_admin",
        "contextId": "guest-default-context",
        "workspaceId": "guest-default-workspace",
        "workspace_id": "guest-default-workspace",
        "userId": "user_admin",
        "status": "completed",
        "sourcesRequested": ["github"],
        "items": [],
        "logs": [],
    })

    assert payload == {
        "runId": "collect_test",
        "taskType": "subtitles",
        "status": "completed",
        "sourcesRequested": ["github"],
        "items": [],
        "logs": [],
    }


def test_collect_run_summary_accepts_task_type_for_display() -> None:
    summary = StudioResearchCollectRunSummary.model_validate({
        "runId": "subtitles_test",
        "status": "completed",
        "taskType": "subtitles",
    })

    assert summary.task_type == "subtitles"


def test_batch_run_summary_payload_strips_legacy_workspace_fields() -> None:
    payload = _batch_run_summary_payload({
        "runId": "batch_test",
        "tenantId": "tenant_admin",
        "contextId": "guest-default-context",
        "workspaceId": "guest-default-workspace",
        "workspace_id": "guest-default-workspace",
        "userId": "user_admin",
        "status": "completed",
        "initial": {"totalIdeas": 0, "needCrawl": 0, "needEvaluate": 0, "needWorkflow": 0},
        "totals": {"success": 0, "failed": 0, "workflowRateOver4": 0},
        "evaluationResults": [],
        "errors": [],
        "logs": [],
    })

    assert payload == {
        "runId": "batch_test",
        "tenantId": "tenant_admin",
        "userId": "user_admin",
        "status": "completed",
        "initial": {"totalIdeas": 0, "needCrawl": 0, "needEvaluate": 0, "needWorkflow": 0},
        "totals": {"success": 0, "failed": 0, "workflowRateOver4": 0},
        "evaluationResults": [],
        "errors": [],
        "logs": [],
    }


def test_batch_run_summary_payload_orders_results_and_errors_by_processing_time() -> None:
    payload = _batch_run_summary_payload({
        "runId": "batch_ordered",
        "evaluationResults": [
            {"sourceId": "old", "completedAt": "2026-07-01T10:00:00+00:00"},
            {"sourceId": "new", "completedAt": "2026-07-02T10:00:00+00:00"},
        ],
        "errors": [
            {"sourceId": "old", "timestamp": "2026-07-01T10:00:00+00:00"},
            {"sourceId": "new", "timestamp": "2026-07-02T10:00:00+00:00"},
        ],
    })

    assert [item["sourceId"] for item in payload["evaluationResults"]] == ["new", "old"]
    assert [item["sourceId"] for item in payload["errors"]] == ["new", "old"]


def _vector_workflow_payload(workflow_id: str) -> dict[str, Any]:
    return {
        "workflowId": workflow_id,
        "name": "Research Vector Workflow",
        "category": "research",
        "status": "draft",
        "executionProfile": {"mode": "research", "symbol": "SPY", "timeframe": "1d", "duration": "180d", "timezone": "America/New_York"},
        "workflowConfig": {"runtimeMode": "research", "timezone": "America/New_York", "liveTradingEnabled": False},
        "universeSpec": {"symbols": ["SPY"], "primaryTimeframe": "1d", "currency": "USD"},
        "dataSubscriptionSpec": {
            "subscriptions": [
                {
                    "subscriptionId": "bars:SPY:1d",
                    "symbol": "SPY",
                    "stream": "bars",
                    "timeframe": "1d",
                    "historyLookback": "180d",
                    "realtimeRequired": True,
                }
            ]
        },
        "runtimeSpecs": {
            "riskSpec": {"schemaVersion": "risk.v2"},
            "eeSpec": {"schemaVersion": "ee.v2"},
            "orderSpec": {"schemaVersion": "order.v2"},
        },
        "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": True},
        "outputContract": {"type": "trade_signal_batch", "publishable": True},
        "nodes": [
            {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "SPY", "timeframe": "1d", "lookbackBars": 180}},
            {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {"rsiLen": 14}},
            {
                "nodeId": "decision",
                "type": "decision.signal_rule_engine",
                "title": "Decision",
                "config": {
                    "version": "signal_rule_engine.dsl.v1",
                    "direction": "long_only",
                    "combine": "all",
                    "entryRules": [
                        {
                            "id": "close_above_hma",
                            "left": {"type": "bar", "field": "close"},
                            "operator": "gt",
                            "right": {"type": "feature", "ref": "hma"},
                        }
                    ],
                    "exitRules": [],
                },
            },
            {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
        ],
        "edges": [
            {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
            {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$.data"},
            {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
        ],
        "outputNodeId": "signals",
    }


class _StudioService:
    def __init__(self) -> None:
        self._workflow_engine = StrategyStudioWorkflowEngine()
        self.saved_workflow: StrategyStudioWorkflowDefinition | None = None

    async def save_workflow(self, workflow: StrategyStudioWorkflowDefinition, **_kwargs: Any) -> Any:
        self.saved_workflow = workflow
        return SimpleNamespace(workflow=workflow, updated_at="2026-06-30T00:00:00+00:00")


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

    async def get_source(self, source_id: str, **_kwargs: Any) -> dict[str, Any] | None:
        return deepcopy(self.source) if source_id == self.source["sourceId"] else None

    async def find_source_by_url(self, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
        return None

    async def find_source_by_identity_key(self, **_kwargs: Any) -> dict[str, Any] | None:
        return None

    async def create_source(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.source = {
            "sourceId": payload["source_id"],
            "sourceType": payload["source_type"],
            "title": payload["title"],
            "url": payload.get("url"),
            "author": payload.get("author"),
            "publishedAt": payload.get("published_at"),
            "collectedAt": payload["collected_at"].isoformat() if hasattr(payload["collected_at"], "isoformat") else payload["collected_at"],
            "rawContentHash": payload.get("raw_content_hash"),
            "symbolsMentioned": list(payload.get("symbols_mentioned") or []),
            "timeframesMentioned": list(payload.get("timeframes_mentioned") or []),
            "hasCode": bool(payload.get("has_code")),
            "publicCode": bool(payload.get("public_code")),
            "rightsStatus": payload.get("rights_status") or "public_summary",
            "processingStatus": payload.get("processing_status") or "collected",
            "duplicateOfSourceId": payload.get("duplicate_of_source_id"),
            "source": dict(payload.get("source") or {}),
        }
        return deepcopy(self.source)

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
        has_code: bool | None = None,
        public_code: bool | None = None,
    ) -> dict[str, Any] | None:
        assert source_id == self.source["sourceId"]
        if title is not None:
            self.source["title"] = title
        if raw_content_hash is not None:
            self.source["rawContentHash"] = raw_content_hash
        if has_code is not None:
            self.source["hasCode"] = has_code
        if public_code is not None:
            self.source["publicCode"] = public_code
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
            "linkedStrategyId": linked_strategy_id,
            "metadata": dict(metadata),
        }
        return deepcopy(self.action)

    async def latest_action(self, source_id: str) -> dict[str, Any] | None:
        assert source_id == self.source["sourceId"]
        return deepcopy(self.action) if self.action is not None else None


class _BatchResearchRepository:
    def __init__(self) -> None:
        self.run: dict[str, Any] = {
            "runId": "idea_batch_resume",
            "tenantId": "default",
            "contextId": "context-test",
            "userId": "guest",
            "status": "paused",
            "startedAt": "2026-07-02T01:00:00",
            "finishedAt": None,
            "initial": {"needCrawl": 2, "needEvaluate": 3, "needWorkflow": 1},
            "totals": {"crawled": 1, "evaluated": 1, "workflowGenerated": 0},
            "evaluationResults": [],
            "errors": [],
            "logs": ["batch run paused by user"],
            "llmPausedUntil": None,
            "currentSourceId": "src_resume",
            "currentSourceTitle": None,
        }
        self.source = {
            "sourceId": "src_resume",
            "sourceType": "github",
            "title": "Resume Candidate Idea",
            "rightsStatus": "public",
            "processingStatus": "collected",
            "source": {},
        }

    async def get_source(self, source_id: str, **_kwargs: Any) -> dict[str, Any] | None:
        return deepcopy(self.source) if source_id == self.source["sourceId"] else None

    async def latest_evaluation(self, _source_id: str) -> dict[str, Any] | None:
        return None

    async def latest_action(self, _source_id: str) -> dict[str, Any] | None:
        return None

    async def get_batch_run(self, run_id: str) -> dict[str, Any] | None:
        return deepcopy(self.run) if run_id == self.run["runId"] else None

    async def save_batch_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.run = deepcopy(dict(payload))
        return deepcopy(self.run)

    async def latest_batch_run(self, **_kwargs: Any) -> dict[str, Any] | None:
        return deepcopy(self.run)


class _MultiResearchRepository:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.sources: dict[str, dict[str, Any]] = {}
        for source_id, url in (
            ("src_first", "https://example.test/first"),
            ("src_second", "https://example.test/second"),
        ):
            self.sources[source_id] = {
                "sourceId": source_id,
                "sourceType": "website",
                "title": source_id,
                "url": url,
                "author": None,
                "publishedAt": None,
                "collectedAt": now.isoformat(),
                "rawContentHash": "hash",
                "symbolsMentioned": [],
                "timeframesMentioned": [],
                "hasCode": False,
                "publicCode": False,
                "rightsStatus": "public_summary",
                "processingStatus": "crawl_pending",
                "duplicateOfSourceId": None,
                "source": {
                    "contentUrl": url,
                    "crawlRunId": "crawl_multi",
                },
            }
        self.run: dict[str, Any] = {
            "runId": "crawl_multi",
            "status": "running",
            "startedAt": now,
            "finishedAt": None,
            "sourcesRequested": ["crawl"],
            "totalFound": 2,
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": [
                {
                    "sourceType": "website",
                    "url": source["url"],
                    "title": source["title"],
                    "textSummary": None,
                    "sourceId": source["sourceId"],
                    "status": "queued",
                    "error": None,
                }
                for source in self.sources.values()
            ],
            "logs": ["queued 2 URL crawl jobs"],
        }

    async def get_source(self, source_id: str, **_kwargs: Any) -> dict[str, Any] | None:
        source = self.sources.get(source_id)
        return deepcopy(source) if source is not None else None

    async def update_source_status(self, source_id: str, status: str) -> None:
        self.sources[source_id]["processingStatus"] = status

    async def update_source_payload(
        self,
        source_id: str,
        *,
        source: Mapping[str, Any],
        title: str | None = None,
        raw_content_hash: str | None = None,
        has_code: bool | None = None,
        public_code: bool | None = None,
    ) -> dict[str, Any] | None:
        if title is not None:
            self.sources[source_id]["title"] = title
        if raw_content_hash is not None:
            self.sources[source_id]["rawContentHash"] = raw_content_hash
        if has_code is not None:
            self.sources[source_id]["hasCode"] = has_code
        if public_code is not None:
            self.sources[source_id]["publicCode"] = public_code
        self.sources[source_id]["source"] = dict(source)
        return deepcopy(self.sources[source_id])

    async def get_collect_run(self, run_id: str) -> dict[str, Any] | None:
        return deepcopy(self.run) if run_id == self.run["runId"] else None

    async def save_collect_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self.run = deepcopy(dict(payload))
        return deepcopy(self.run)

    async def latest_evaluation(self, source_id: str) -> dict[str, Any] | None:
        assert source_id in self.sources
        return None

    async def latest_action(self, source_id: str) -> dict[str, Any] | None:
        assert source_id in self.sources
        return None


def test_crawl_failure_pushes_run_and_source_snapshots() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["sourceType"] = "github"
        repository.source["url"] = "https://github.com/example/missing"
        repository.source["source"]["contentUrl"] = "https://github.com/example/missing"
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


def test_resume_batch_run_persists_resumed_status() -> None:
    async def scenario() -> None:
        repository = _BatchResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        scheduled: list[str] = []
        service._schedule_batch_run = scheduled.append  # type: ignore[method-assign]

        resumed = await service.resume_batch_run("idea_batch_resume")
        stored = await repository.get_batch_run("idea_batch_resume")

        assert resumed.status == "queued"
        assert stored is not None
        assert stored["status"] == "queued"
        assert stored["currentSourceId"] == "src_resume"
        assert stored["currentSourceTitle"] == "Resume Candidate Idea"
        assert stored["resumedAt"] is not None
        assert stored["logs"][-1].endswith("batch run resumed by user")
        assert scheduled == ["idea_batch_resume"]
        resumed_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.batch.resumed"
        ]
        assert resumed_events
        assert resumed_events[-1]["run"]["status"] == "queued"

    asyncio.run(scenario())


def test_batch_update_pushes_current_source_snapshot() -> None:
    async def scenario() -> None:
        repository = _BatchResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]

        await service._publish_batch_update(repository.run, event_type="research.batch.progress")

        event = publisher.messages[-1][1]
        assert event["eventType"] == "research.batch.progress"
        assert event["source"]["sourceId"] == "src_resume"
        assert event["source"]["title"] == "Resume Candidate Idea"

    asyncio.run(scenario())


def test_batch_error_detail_includes_llm_timeout_context() -> None:
    error = ResearchEvaluationError(
        "ReadTimeout",
        status="llm_request_failed",
        llm_log_id="llm_log_timeout",
        duration_ms=300027.33,
        timeout_seconds=300,
        model="gpt-4o-mini",
    )
    detail = StudioResearchService._batch_error_detail(
        error,
        stage="process_source",
        operation="evaluate_source",
        source={
            "sourceType": "github",
            "title": "Slow idea",
            "url": "https://github.com/example/slow",
            "source": {},
        },
    )

    assert "waited 300s" in detail["message"]
    assert "configured timeout 300s" in detail["message"]
    assert detail["llmLogId"] == "llm_log_timeout"
    assert detail["durationSeconds"] == 300.0
    assert detail["timeoutSeconds"] == 300
    assert detail["model"] == "gpt-4o-mini"


def test_latest_batch_run_enriches_source_titles() -> None:
    async def scenario() -> None:
        repository = _BatchResearchRepository()
        repository.run["errors"] = [
            {
                "sourceId": "src_resume",
                "stage": "process_source",
                "error": "ReadTimeout",
                "timestamp": "2026-07-02T01:41:33+00:00",
            }
        ]
        repository.run["evaluationResults"] = [{"sourceId": "src_resume"}]
        repository.run["logs"] = ["2026-07-02T01:42:00+00:00 src_resume: evaluating idea"]

        async def latest_evaluation(_source_id: str) -> dict[str, Any] | None:
            return {
                "createdAt": "2026-07-02T01:40:00+00:00",
                "recommendedAction": "review",
                "overallScore": 81,
                "researchValueScore": 77,
                "clarityScore": 73,
            }

        repository.latest_evaluation = latest_evaluation  # type: ignore[method-assign]
        service = StudioResearchService(repository)  # type: ignore[arg-type]

        run = await service.latest_batch_run(user_id="guest")

        assert run is not None
        assert run.current_source_title == "Resume Candidate Idea"
        assert run.errors[0]["sourceTitle"] == "Resume Candidate Idea"
        assert run.evaluation_results[0]["completedAt"] == "2026-07-02T01:42:00+00:00"
        assert run.evaluation_results[0]["scores"] == {
            "overallScore": 81,
            "researchValueScore": 77,
            "clarityScore": 73,
        }

    asyncio.run(scenario())


def test_crawl_run_processes_sources_serially() -> None:
    async def scenario() -> None:
        repository = _MultiResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        first_started = threading.Event()
        first_can_finish = threading.Event()
        fetched_urls: list[str] = []

        def fetch_candidate(_source_type: str, url: str) -> dict[str, Any]:
            fetched_urls.append(url)
            if url.endswith("/first"):
                first_started.set()
                assert first_can_finish.wait(timeout=2)
            return {
                "url": url,
                "title": url.rsplit("/", 1)[-1],
                "summary": f"summary for {url}",
                "media_urls": [],
                "published_at": None,
            }

        service._fetch_direct_url_candidate = fetch_candidate  # type: ignore[method-assign]
        task = asyncio.create_task(service._crawl_run_task("crawl_multi", ["src_first", "src_second"]))
        assert await asyncio.to_thread(first_started.wait, 2)

        running_run = await repository.get_collect_run("crawl_multi")
        assert running_run is not None
        item_statuses = {
            item["sourceId"]: item["status"]
            for item in running_run["items"]
        }
        assert item_statuses == {"src_first": "running", "src_second": "queued"}

        first_can_finish.set()
        await task

        assert fetched_urls == ["https://example.test/first", "https://example.test/second"]
        assert repository.run["status"] == "completed"
        assert [item["status"] for item in repository.run["items"]] == ["completed", "completed"]
        assert repository.run["totalCreated"] == 2

    asyncio.run(scenario())


def test_direct_url_crawl_retries_once_when_manual_browser_session_is_closed() -> None:
    service = StudioResearchService(_ResearchRepository())  # type: ignore[arg-type]
    calls: list[str] = []

    def fetch_rendered(_source_type: str, url: str) -> dict[str, Any]:
        calls.append(url)
        if len(calls) == 1:
            raise RuntimeError("Manual browser intervention was interrupted because the crawler browser context was closed")
        return {
            "url": url,
            "title": "Recovered",
            "summary": "Recovered page text",
            "media_urls": [],
            "published_at": None,
        }

    service._fetch_rendered_url_candidate = fetch_rendered  # type: ignore[method-assign]

    candidate = service._fetch_direct_url_candidate("tradingview", "https://www.tradingview.com/script/example/")

    assert candidate["title"] == "Recovered"
    assert calls == [
        "https://www.tradingview.com/script/example/",
        "https://www.tradingview.com/script/example/",
    ]


def test_direct_url_crawl_retries_once_when_rendered_browser_page_is_closed() -> None:
    service = StudioResearchService(_ResearchRepository())  # type: ignore[arg-type]
    calls: list[str] = []
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]

    def fetch_rendered(_source_type: str, url: str) -> dict[str, Any]:
        calls.append(url)
        if len(calls) == 1:
            raise Exception("Mouse.wheel: Target page, context or browser has been closed")
        return {
            "url": url,
            "title": "Recovered after close",
            "summary": "Recovered page text",
            "media_urls": [],
            "published_at": None,
        }

    service._fetch_rendered_url_candidate = fetch_rendered  # type: ignore[method-assign]

    candidate = service._fetch_direct_url_candidate("tradingview", "https://www.tradingview.com/script/example/")

    assert candidate["title"] == "Recovered after close"
    assert calls == [
        "https://www.tradingview.com/script/example/",
        "https://www.tradingview.com/script/example/",
    ]
    assert progress_messages == [
        "browser session closed during rendered crawl; reopening browser and retrying https://www.tradingview.com/script/example/"
    ]


def test_crawl_progress_from_rendered_browser_is_pushed_to_run_logs() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["sourceType"] = "tradingview"
        repository.source["url"] = "https://www.tradingview.com/script/example/"
        repository.source["source"]["contentUrl"] = "https://www.tradingview.com/script/example/"
        repository.run["items"][0]["sourceType"] = "tradingview"
        repository.run["items"][0]["url"] = repository.source["url"]
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]

        def render(_source_type: str, url: str) -> dict[str, Any]:
            service._emit_rendered_crawl_progress(f"manual browser page closed; opening a new page for {url}")
            return {
                "url": url,
                "title": "Recovered",
                "summary": "Recovered page text",
                "media_urls": [],
                "published_at": None,
            }

        service._fetch_rendered_url_candidate = render  # type: ignore[method-assign]

        await service._crawl_source_task("src_realtime", crawl_run_id="crawl_realtime")
        await asyncio.sleep(0)

        assert any("opening a new page" in log for log in repository.run["logs"])
        progress_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.crawl.progress"
        ]
        assert progress_events
        assert any("opening a new page" in str(event.get("message") or "") for event in progress_events)
        assert any(
            any("opening a new page" in log for log in event["run"]["logs"])
            for event in progress_events
        )

    asyncio.run(scenario())


def test_crawler_manual_intervention_has_a_finite_default_timeout(monkeypatch: Any) -> None:
    monkeypatch.delenv("STRATEGY_STUDIO_CRAWLER_MANUAL_INTERVENTION_TIMEOUT_SECONDS", raising=False)
    assert StudioResearchService._crawler_manual_intervention_timeout_seconds() == 120.0

    monkeypatch.setenv("STRATEGY_STUDIO_CRAWLER_MANUAL_INTERVENTION_TIMEOUT_SECONDS", "0")
    assert StudioResearchService._crawler_manual_intervention_timeout_seconds() == 120.0


def test_tradingview_pinescript_can_be_extracted_from_pine_facade_response() -> None:
    service = StudioResearchService(_ResearchRepository())  # type: ignore[arg-type]
    payload = {
        "source": "//@version=6\nindicator('Example', overlay=true)\nplot(close)\n",
    }

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        @staticmethod
        def read() -> bytes:
            return json.dumps(payload).encode("utf-8")

    with patch("src.strategy_studio_service.research_service.urllib.request.urlopen", return_value=Response()):
        pinescript = service._fetch_tradingview_pinescript_from_facade_url(  # type: ignore[attr-defined]
            "https://pine-facade.tradingview.com/pine-facade/get/PUB%3Bexample/1?no_4xx=true"
        )

    assert pinescript == payload["source"].strip()


def test_crawler_headless_env_defaults_to_true() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert StudioResearchService._env_bool("STRATEGY_STUDIO_CRAWLER_HEADLESS", default=True) is True
    with patch.dict(os.environ, {"STRATEGY_STUDIO_CRAWLER_HEADLESS": "false"}, clear=True):
        assert StudioResearchService._env_bool("STRATEGY_STUDIO_CRAWLER_HEADLESS", default=True) is False
    with patch.dict(os.environ, {"STRATEGY_STUDIO_CRAWLER_HEADLESS": "invalid"}, clear=True):
        assert StudioResearchService._env_bool("STRATEGY_STUDIO_CRAWLER_HEADLESS", default=True) is True


def test_crawler_browser_channel_defaults_to_bundled_chromium() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert StudioResearchService._crawler_browser_channel() is None
    with patch.dict(os.environ, {"STRATEGY_STUDIO_CRAWLER_BROWSER_CHANNEL": "chromium"}, clear=True):
        assert StudioResearchService._crawler_browser_channel() is None
    with patch.dict(os.environ, {"STRATEGY_STUDIO_CRAWLER_BROWSER_CHANNEL": "chrome"}, clear=True):
        assert StudioResearchService._crawler_browser_channel() == "chrome"


def test_tradingview_crawl_marks_source_as_public_code_when_pinescript_is_saved() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["sourceType"] = "tradingview"
        repository.source["url"] = "https://www.tradingview.com/script/example/"
        repository.source["source"]["contentUrl"] = "https://www.tradingview.com/script/example/"
        repository.run["items"][0]["sourceType"] = "tradingview"
        repository.run["items"][0]["url"] = repository.source["url"]
        service = StudioResearchService(repository)  # type: ignore[arg-type]

        def fetch_candidate(_source_type: str, url: str) -> dict[str, Any]:
            return {
                "url": url,
                "title": "Open Source Indicator",
                "summary": "Indicator description",
                "media_urls": [],
                "published_at": None,
                "pinescript": "//@version=6\nindicator('Example')\nplot(close)",
                "pinescript_source_url": url,
                "pinescript_fetched_at": "2026-06-25T00:00:00+00:00",
            }

        service._fetch_direct_url_candidate = fetch_candidate  # type: ignore[method-assign]

        await service._crawl_source_task("src_realtime", crawl_run_id="crawl_realtime")

        assert repository.source["source"]["pinescript"].startswith("//@version=6")
        assert repository.source["hasCode"] is True
        assert repository.source["publicCode"] is True

    asyncio.run(scenario())


def test_enqueue_source_crawl_pushes_queued_run_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_crawl_run = lambda _run_id, _source_ids, **_kwargs: None  # type: ignore[method-assign]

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


def test_create_sources_from_url_saves_placeholder_before_scheduling_crawl() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        service = StudioResearchService(repository)  # type: ignore[arg-type]
        scheduled: list[tuple[str, list[str]]] = []

        def schedule(run_id: str, source_ids: list[str], **_kwargs: Any) -> None:
            assert source_ids
            assert repository.source["sourceId"] == source_ids[0]
            assert repository.source["processingStatus"] == "crawl_pending"
            assert repository.run["runId"] == run_id
            assert repository.run["items"][0]["sourceId"] == source_ids[0]
            scheduled.append((run_id, list(source_ids)))

        service._schedule_crawl_run = schedule  # type: ignore[method-assign]

        sources = await service.create_sources_from_input_for_user(
            StudioResearchInputRequest(content="https://www.tradingview.com/v/WhBzgfDu/"),
            owner_user_id="user_admin",
            allow_url_batch=True,
        )

        assert len(sources) == 1
        assert scheduled == [(repository.run["runId"], [sources[0].source_id])]

    asyncio.run(scenario())


def test_enqueue_source_evaluation_pushes_queued_source_snapshot() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_source_evaluation = lambda _source_id, **_kwargs: None  # type: ignore[method-assign]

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
        service._schedule_subtitle_generation = lambda _source_id, **_kwargs: None  # type: ignore[method-assign]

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
        repository.source["source"]["description"] = "Original video idea summary."
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        async def download_subtitle(
            _command: str,
            _url: str,
            *,
            progress_callback: Any = None,
        ) -> dict[str, str]:
            return {
                "text": "Hello world.",
                "language": "en",
                "format": "vtt",
            }

        async def download_metadata(
            _command: str,
            _url: str,
            *,
            progress_callback: Any = None,
        ) -> dict[str, Any]:
            return {
                "title": "RMO as a Confirmation Indicator",
                "description": "Video page description with setup notes.\n\nNo comments are included.",
                "uploader": "Stonehill Forex",
                "duration": 612,
                "upload_date": "20260701",
            }

        service._download_youtube_subtitle_async = download_subtitle  # type: ignore[method-assign]
        service._download_youtube_metadata_async = download_metadata  # type: ignore[method-assign]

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
        assert event["source"]["title"] == "RMO as a Confirmation Indicator"
        assert event["source"]["source"]["subtitleText"] == "Hello world."
        assert event["source"]["source"]["description"] == "Video page description with setup notes.\n\nNo comments are included."
        assert event["source"]["source"]["subtitleStatus"] == "completed"

    asyncio.run(scenario())


def test_youtube_crawl_updates_video_metadata_without_rendered_page() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]
        rendered_calls: list[str] = []

        def fetch_rendered(_source_type: str, url: str) -> dict[str, Any]:
            rendered_calls.append(url)
            raise AssertionError("YouTube crawl must not fetch rendered page content")

        async def download_subtitle(
            _command: str,
            _url: str,
            *,
            progress_callback: Any = None,
        ) -> dict[str, str]:
            if progress_callback is not None:
                await progress_callback("yt-dlp stdout: [youtube] fetching subtitles")
            return {
                "text": "Transcript line one.\nTranscript line two.",
                "language": "en",
                "format": "vtt",
            }

        async def download_metadata(
            _command: str,
            _url: str,
            *,
            progress_callback: Any = None,
        ) -> dict[str, Any]:
            if progress_callback is not None:
                await progress_callback("yt-dlp stdout: [youtube] fetching video metadata")
            return {
                "title": "RMO as a Confirmation Indicator",
                "description": "Video page description with setup notes.\n\nNo comments are included.",
                "uploader": "Stonehill Forex",
                "duration": 612,
                "upload_date": "20260701",
            }

        service._fetch_direct_url_candidate = fetch_rendered  # type: ignore[method-assign]
        service._download_youtube_subtitle_async = download_subtitle  # type: ignore[method-assign]
        service._download_youtube_metadata_async = download_metadata  # type: ignore[method-assign]
        service._resolve_youtube_caption_command = lambda: "/opt/bin/yt-dlp"  # type: ignore[method-assign]

        await service._crawl_source_task("src_realtime", crawl_run_id="crawl_realtime")

        assert rendered_calls == []
        assert repository.source["processingStatus"] == "collected"
        assert repository.source["title"] == "RMO as a Confirmation Indicator"
        assert repository.source["source"]["description"] == "Video page description with setup notes.\n\nNo comments are included."
        assert repository.source["source"]["duration"] == 612
        assert repository.source["source"]["subtitleText"] == "Transcript line one.\nTranscript line two."
        assert repository.source["source"]["subtitleStatus"] == "completed"
        assert any("fetching video metadata" in log for log in repository.run["logs"])
        assert any("yt-dlp stdout" in log for log in repository.run["logs"])
        completed_events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research" and payload.get("eventType") == "research.crawl.completed"
        ]
        assert len(completed_events) == 1

    asyncio.run(scenario())


def test_ytdlp_command_can_be_resolved_from_configured_directory(tmp_path) -> None:
    command = tmp_path / "yt-dlp"
    command.write_text("#!/bin/sh\n", encoding="utf-8")
    command.chmod(0o755)

    with patch.dict(os.environ, {"STRATEGY_STUDIO_YT_DLP_DIR": str(tmp_path)}, clear=False):
        assert StudioResearchService._resolve_youtube_caption_command() == str(command)


def test_youtube_subtitle_download_streams_ytdlp_progress(tmp_path) -> None:
    async def scenario() -> None:
        command = tmp_path / "yt-dlp"
        command.write_text(
            """#!/bin/sh
set -eu
output=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--output" ]; then
    shift
    output="$1"
  fi
  shift || true
done
echo "[youtube] fetching video metadata"
echo "[info] writing subtitles" >&2
cat > "${output}.en.vtt" <<'EOF'
WEBVTT

00:00:00.000 --> 00:00:01.000
Hello from subtitles.
EOF
""",
            encoding="utf-8",
        )
        command.chmod(0o755)
        service = StudioResearchService(None)  # type: ignore[arg-type]
        progress: list[str] = []

        subtitle = await service._download_youtube_subtitle_async(  # type: ignore[attr-defined]
            str(command),
            "https://www.youtube.com/watch?v=example",
            progress_callback=lambda message: asyncio.to_thread(progress.append, message),
        )

        assert subtitle is not None
        assert subtitle["text"] == "Hello from subtitles."
        assert any("fetching video metadata" in message for message in progress)
        assert any("writing subtitles" in message for message in progress)
        assert any("subtitle files" in message for message in progress)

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


def test_link_strategy_action_publishes_source_update() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]

        _, source = await service.apply_action(
            "src_realtime",
            StudioResearchActionRequest(
                actionType="link_strategy",
                linkedWorkflowId="wf-research-linked",
                metadata={"source": "workflow_save"},
            ),
        )

        assert source.latest_action is not None
        assert source.latest_action["linkedWorkflowId"] == "wf-research-linked"
        assert source.source["linkedWorkflowId"] == "wf-research-linked"
        event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.source.action_applied"
        )
        assert event["sourceId"] == "src_realtime"
        assert event["source"]["source"]["linkedWorkflowId"] == "wf-research-linked"
        assert event["source"]["latestAction"]["linkedWorkflowId"] == "wf-research-linked"

    asyncio.run(scenario())


def test_update_source_notes_overwrites_without_action_record() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        service = StudioResearchService(repository, publisher=publisher)  # type: ignore[arg-type]

        await service.update_source_notes("src_realtime", "first note")
        source = await service.update_source_notes("src_realtime", "replacement note")

        assert source.source["notes"] == "replacement note"
        assert "notesUpdatedAt" in source.source
        assert repository.action is None
        events = [
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.source.notes_updated"
        ]
        assert events[-1]["source"]["source"]["notes"] == "replacement note"

    asyncio.run(scenario())


def test_evaluate_source_sends_brief_target_and_idea_json_attachment() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["source"]["description"] = "Use EMA cross with volume confirmation."
        llm = _ResearchLlm()
        service = StudioResearchService(repository, llm_service=llm)  # type: ignore[arg-type]

        evaluation = await service.evaluate_source("src_realtime")

        assert evaluation["sourceId"] == "src_realtime"
        assert len(llm.calls) == 1
        assert llm.calls[0]["max_attempts"] == 1
        assert llm.calls[0]["timeout_seconds"] == 300
        variables = llm.calls[0]["variables"]
        assert variables["ideaDescription"] == (
            "Evaluate the research idea in idea.json "
            "(title=watch; sourceType=youtube; url=https://www.youtube.com/watch?v=example)."
        )
        assert "Use EMA cross with volume confirmation." not in variables["ideaDescription"]
        assert "source" not in variables
        assert variables["attachment_context_hint"].startswith("idea.json contains")
        assert variables["files"][0]["name"] == "idea.json"
        assert variables["files"][0]["mime_type"] == "application/json"
        assert len(variables["files"]) == 1
        assert '"description": "Use EMA cross with volume confirmation."' in variables["files"][0]["content"]
        assert '"rawContentHash"' not in variables["files"][0]["content"]

    asyncio.run(scenario())


def test_evaluate_source_task_keeps_parse_failed_status_for_array_payload() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        notifications = _CaptureNotification()
        llm = _ArrayResearchLlm()
        service = StudioResearchService(
            repository,
            llm_service=llm,
            publisher=publisher,
            notification_manager=notifications,
        )  # type: ignore[arg-type]

        await service._evaluate_source_task("src_realtime")

        assert repository.source["processingStatus"] == "llm_parse_failed"
        event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.evaluation.failed"
        )
        assert event["status"] == "llm_parse_failed"
        assert event["llmLogId"] == "llm_log_array"
        assert "parsed array" in event["error"]
        assert event["source"]["processingStatus"] == "llm_parse_failed"
        assert notifications.items[0]["level"] == "error"
        assert notifications.items[0]["category"] == "strategy_studio.research"
        assert notifications.items[0]["metadata"]["llmLogId"] == "llm_log_array"
        notification_event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "cloud.strategy_studio.notifications"
        )
        assert notification_event["metadata"]["event"] == "research.evaluation.failed"

    asyncio.run(scenario())


def test_evaluate_source_task_rejects_when_evaluation_does_not_require_workflow() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        llm = _ResearchLlm()
        service = StudioResearchService(repository, llm_service=llm, publisher=publisher)  # type: ignore[arg-type]

        await service._evaluate_source_task("src_realtime")

        assert repository.source["processingStatus"] == "reject"
        assert repository.action is not None
        assert repository.action["actionType"] == "reject"
        event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.workflow.rejected"
        )
        assert event["status"] == "reject"
        assert event["source"]["processingStatus"] == "reject"

    asyncio.run(scenario())


def test_evaluate_source_task_generates_and_links_workflow_when_recommended() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        llm = _WorkflowResearchLlm()
        studio = _StudioService()
        service = StudioResearchService(
            repository,
            llm_service=llm,  # type: ignore[arg-type]
            studio_service=studio,
            publisher=publisher,
        )
        repository.evaluation = {
            "evaluationId": "eval_existing",
            "sourceId": "src_realtime",
            "overallScore": 82,
            "recommendedAction": "review",
            "strategySummary": "Vector strategy",
        }

        await service._continue_after_evaluation("src_realtime", repository.evaluation)
        while service._workflow_generation_tasks:  # type: ignore[attr-defined]
            await asyncio.sleep(0)

        assert studio.saved_workflow is not None
        assert studio.saved_workflow.output_contract.type == "trade_signal_batch"
        assert studio.saved_workflow.output_node_id == "signals"
        assert repository.source["processingStatus"] == "workflow_generated"
        assert repository.action is not None
        assert repository.action["actionType"] == "link_strategy"
        assert repository.action["linkedWorkflowId"] == studio.saved_workflow.workflow_id
        assert repository.source["source"]["linkedWorkflowId"] == studio.saved_workflow.workflow_id
        assert [call["module"] for call in llm.calls] == ["strategy_research_workflow"]
        assert llm.calls[0]["max_attempts"] == 1
        assert llm.calls[0]["timeout_seconds"] == 300
        event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.workflow.completed"
        )
        assert event["workflowId"] == studio.saved_workflow.workflow_id

    asyncio.run(scenario())


def test_enqueue_workflow_generation_returns_before_llm_runs() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        publisher = _CapturePublisher()
        llm = _WorkflowResearchLlm()
        service = StudioResearchService(repository, llm_service=llm, publisher=publisher)  # type: ignore[arg-type]
        service._schedule_workflow_generation = lambda _source_id, _payload, **_kwargs: None  # type: ignore[method-assign]
        repository.evaluation = {
            "evaluationId": "eval_existing",
            "sourceId": "src_realtime",
            "overallScore": 82,
            "recommendedAction": "review",
            "strategySummary": "Vector strategy",
        }

        source = await service.enqueue_workflow_generation("src_realtime", StudioResearchGenerateWorkflowRequest())

        assert source.processing_status == "workflow_generation_pending"
        assert llm.calls == []
        queued_event = next(
            payload
            for channel, payload in publisher.messages
            if channel == "strategy_studio.research"
            and payload.get("eventType") == "research.workflow.queued"
        )
        assert queued_event["status"] == "queued"
        assert queued_event["source"]["processingStatus"] == "workflow_generation_pending"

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


def test_candidate_payload_saves_crawled_tradingview_pinescript() -> None:
    payload = StudioResearchService._candidate_source_payload(  # type: ignore[attr-defined]
        "tradingview",
        {
            "url": "https://www.tradingview.com/script/example/",
            "title": "EMA",
            "summary": "EMA script",
            "pinescript": "//@version=5\nindicator(\"EMA\")\nplot(ta.ema(close, 20))",
            "pinescript_source_url": "https://www.tradingview.com/script/example/",
            "pinescript_fetched_at": "2026-06-25T00:00:00+00:00",
        },
    )

    assert payload["description"] == "EMA script"
    assert payload["pinescript"] == "//@version=5\nindicator(\"EMA\")\nplot(ta.ema(close, 20))"
    assert payload["pinescriptSourceUrl"] == "https://www.tradingview.com/script/example/"
    assert payload["pinescriptFetchedAt"] == "2026-06-25T00:00:00+00:00"


def test_tradingview_recrawl_overwrites_existing_description_when_pinescript_is_found() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        repository.source["sourceType"] = "tradingview"
        repository.source["url"] = "https://www.tradingview.com/script/example/"
        repository.source["source"] = {
            "contentUrl": repository.source["url"],
            "description": "Old partial TradingView description.",
            "crawlStatus": "completed",
        }
        service = StudioResearchService(repository)  # type: ignore[arg-type]

        await service._apply_crawled_candidate(  # type: ignore[attr-defined]
            repository.source,
            "tradingview",
            {
                "url": repository.source["url"],
                "title": "Refreshed TradingView idea",
                "summary": "Fresh full TradingView description.",
                "pinescript": "//@version=6\nindicator(\"Example\")",
            },
        )

        assert repository.source["source"]["description"] == "Fresh full TradingView description."
        assert repository.source["source"]["pinescript"] == "//@version=6\nindicator(\"Example\")"
        assert repository.source["source"]["crawlStatus"] == "completed"

    asyncio.run(scenario())


def test_workflow_validator_allows_secondary_timeframe_market_bars() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(_vector_workflow_payload("wf_drift"))
    workflow.nodes[0].config["timeframe"] = "5m"

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    blocking = [issue for issue in issues if issue.severity == "error"]
    assert not any("timeframe `5m` must match executionProfile.timeframe `1d`" in issue.message for issue in blocking)


def test_candidate_payload_saves_tradingview_pinescript_crawl_message() -> None:
    payload = StudioResearchService._candidate_source_payload(  # type: ignore[attr-defined]
        "tradingview",
        {
            "url": "https://www.tradingview.com/script/example/",
            "title": "EMA",
            "summary": "EMA script",
            "pinescript_crawl_message": "TradingView PineScript source was not found after opening the source code view.",
        },
    )

    assert payload["pinescriptCrawlMessage"] == (
        "TradingView PineScript source was not found after opening the source code view."
    )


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
        assert "Video indicator idea." not in llm.calls[0]["variables"]["ideaDescription"]
        assert "This indicator combines trend and volume confirmation." not in llm.calls[0]["variables"]["ideaDescription"]
        assert '"description": "Video indicator idea."' in files[0]["content"]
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


def test_manual_input_accepts_recommended_action_nested_in_workflow() -> None:
    async def scenario() -> None:
        repository = _ResearchRepository()
        studio_service = _StudioService()
        service = StudioResearchService(repository, studio_service=studio_service)  # type: ignore[arg-type]
        workflow = _vector_workflow_payload("wf_manual_evaluation")
        workflow["recommendedAction"] = "review"
        workflow["nodes"] = [
            {
                "id": item.pop("nodeId"),
                "name": item.pop("title"),
                **item,
            }
            for item in workflow["nodes"]
        ]
        workflow["edges"] = [
            {
                "id": f"edge_{index}",
                "source": item.pop("fromNodeId"),
                "target": item.pop("toNodeId"),
                "targetPort": item.pop("toInputKey"),
                "sourcePath": item.pop("fromPath"),
            }
            for index, item in enumerate(workflow["edges"])
        ]

        _, source = await service.apply_action(
            "src_realtime",
            StudioResearchActionRequest(
                actionType="manual_input",
                metadata={
                    "manualEvaluation": {
                        "workflow": workflow,
                    },
                },
            ),
        )

        assert source.latest_evaluation is not None
        assert source.latest_evaluation["recommendedAction"] == "review"
        assert source.latest_evaluation["workflowId"] == "wf_manual_evaluation"
        assert source.latest_evaluation["strategySummary"].startswith("Imported workflow")
        assert source.source["linkedWorkflowId"] == "wf_manual_evaluation"
        assert studio_service.saved_workflow is not None
        assert studio_service.saved_workflow.nodes[0].node_id == "bars"
        assert studio_service.saved_workflow.edges[0].from_node_id == "bars"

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


def test_tradingview_direct_crawl_normalizes_url_before_render() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    rendered_urls: list[str] = []

    def render(_source_type: str, url: str) -> dict[str, Any]:
        rendered_urls.append(url)
        return {
            "url": url,
            "title": "SMC Confluence + EMA 9/15 + Fib 0.5",
            "summary": "SMC Confluence + EMA 9/15 + Fib 0.5",
        }

    service._fetch_rendered_url_candidate = render  # type: ignore[method-assign]

    candidate = service._fetch_direct_url_candidate(  # type: ignore[attr-defined]
        "tradingview",
        "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/#chart-view-comment-form",
    )

    assert rendered_urls == ["https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"]
    assert candidate["url"] == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"


def test_tradingview_redirect_requires_manual_browser_intervention() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    reason = service._rendered_crawl_manual_intervention_reason(  # type: ignore[attr-defined]
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        final_url="https://www.tradingview.com/support/solutions/43000529348-i-see-the-page-was-not-found/",
        title="Help Center and Support",
        body_text="This isn't the page you're looking for.",
    )

    assert reason == (
        "TradingView browser navigated from "
        "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5 to "
        "https://www.tradingview.com/support/solutions/43000529348-i-see-the-page-was-not-found"
    )


def test_tradingview_v_url_to_script_url_does_not_require_manual_intervention() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    reason = service._rendered_crawl_manual_intervention_reason(  # type: ignore[attr-defined]
        source_type="tradingview",
        requested_url="https://www.tradingview.com/v/WhBzgfDu/",
        final_url="https://www.tradingview.com/script/WhBzgfDu-Machine-Learning-Lorentzian-Classification/",
        title="Machine Learning: Lorentzian Classification",
        body_text="Machine Learning Lorentzian Classification Pine Script indicator",
    )

    assert reason is None


def test_tradingview_navigation_text_does_not_require_manual_intervention() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    reason = service._rendered_crawl_manual_intervention_reason(  # type: ignore[attr-defined]
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
        final_url="https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
        title="Adaptive Support Resistance Pro Signals",
        body_text=(
            "Search Products Community Markets Brokers More Pine Script Terms of Use "
            "Adaptive Support Resistance Pro Signals"
        ),
    )

    assert reason is None


def test_manual_browser_intervention_waits_until_page_is_valid() -> None:
    class FakePage:
        def __init__(self) -> None:
            self._index = 0
            self.snapshots = [
                {
                    "url": "https://www.tradingview.com/support/solutions/43000529348-i-see-the-page-was-not-found/",
                    "title": "Help Center and Support",
                    "body": "This isn't the page you're looking for.",
                },
                {
                    "url": "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
                    "title": "SMC Confluence + EMA 9/15 + Fib 0.5",
                    "body": "This TradingView idea describes a strategy with entries, exits, filters, risk management, "
                    "trend confirmation, and implementation notes for enough content to pass validation.",
                },
            ]
            self.waits = 0

        @property
        def url(self) -> str:
            return self.snapshots[self._index]["url"]

        def title(self) -> str:
            return self.snapshots[self._index]["title"]

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1
            self._index = min(self._index + 1, len(self.snapshots) - 1)

    service = StudioResearchService(None)  # type: ignore[arg-type]
    page = FakePage()
    service._best_rendered_text = lambda fake_page: fake_page.snapshots[fake_page._index]["body"]  # type: ignore[method-assign]

    title, body_text, final_url = service._wait_for_manual_rendered_crawl_intervention(  # type: ignore[attr-defined]
        page,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        reason="TradingView returned a help/not-found page instead of the requested idea page",
        timeout_seconds=10,
    )

    assert page.waits == 1
    assert final_url == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
    assert title == "SMC Confluence + EMA 9/15 + Fib 0.5"
    assert body_text.startswith("This TradingView idea describes")


def test_rendered_browser_cleanup_ignores_already_closed_resources() -> None:
    class ClosedResource:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("Target page, context or browser has been closed")

    page = ClosedResource()
    context = ClosedResource()
    browser = ClosedResource()

    StudioResearchService._close_rendered_browser_resources(  # type: ignore[attr-defined]
        page=page,
        context=context,
        browser=browser,
        close_context=True,
    )

    assert page.close_calls == 1
    assert context.close_calls == 1
    assert browser.close_calls == 1


def test_expand_rendered_page_does_not_click_global_more_navigation() -> None:
    class EmptyLocator:
        @property
        def first(self) -> "EmptyLocator":
            return self

        def count(self) -> int:
            return 0

        def click(self, **_kwargs: Any) -> None:
            raise AssertionError("No locator should be clicked")

    class FakePage:
        def __init__(self) -> None:
            self.selectors: list[str] = []
            self.get_by_text_calls: list[str] = []

        def locator(self, selector: str) -> EmptyLocator:
            self.selectors.append(selector)
            return EmptyLocator()

        def get_by_text(self, label: str, **_kwargs: Any) -> EmptyLocator:
            self.get_by_text_calls.append(label)
            return EmptyLocator()

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

    page = FakePage()

    StudioResearchService._expand_rendered_page(page)  # type: ignore[attr-defined]

    assert page.get_by_text_calls == []
    assert not any("More" in selector for selector in page.selectors)


def test_expand_rendered_page_clicks_scoped_read_more_button() -> None:
    class Locator:
        def __init__(self, page: "FakePage", selector: str) -> None:
            self.page = page
            self.selector = selector

        @property
        def first(self) -> "Locator":
            return self

        def count(self) -> int:
            return 1 if self.selector == "article button:has-text('Read more')" else 0

        def click(self, **_kwargs: Any) -> None:
            self.page.clicked_selectors.append(self.selector)

    class FakePage:
        def __init__(self) -> None:
            self.clicked_selectors: list[str] = []
            self.waits = 0

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

    page = FakePage()

    StudioResearchService._expand_rendered_page(page)  # type: ignore[attr-defined]

    assert page.clicked_selectors == ["article button:has-text('Read more')"]
    assert page.waits == 1


def test_tradingview_ready_wait_uses_content_or_source_selector() -> None:
    class Locator:
        def __init__(self, page: "FakePage", selector: str) -> None:
            self.page = page
            self.selector = selector

        def count(self) -> int:
            return 1 if self.selector == "button[aria-label*='source' i]" and self.page.waits >= 2 else 0

    class FakePage:
        def __init__(self) -> None:
            self.waits = 0
            self.selectors: list[str] = []

        def locator(self, selector: str) -> Locator:
            self.selectors.append(selector)
            return Locator(self, selector)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]
    page = FakePage()

    service._wait_for_rendered_page_ready(  # type: ignore[attr-defined]
        page,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/example/",
    )

    assert page.waits == 2
    assert "button[aria-label*='source' i]" in page.selectors
    assert progress_messages == ["TradingView page content is ready for https://www.tradingview.com/script/example/"]


def test_tradingview_pinescript_fetch_clicks_source_code_and_extracts_lines() -> None:
    pinescript_lines = [
        "//@version=5",
        "indicator(\"EMA\")",
        "ema20 = ta.ema(close, 20)",
        "plot(ema20)",
    ]

    class Locator:
        def __init__(self, page: "FakePage", selector: str, index: int | None = None) -> None:
            self.page = page
            self.selector = selector
            self.index = index

        @property
        def first(self) -> "Locator":
            return Locator(self.page, self.selector, 0)

        def count(self) -> int:
            if self.selector == "article a:has-text('Source code')":
                return 1
            if self.selector == ".cm-line" and self.page.source_opened:
                return len(pinescript_lines)
            return 0

        def nth(self, index: int) -> "Locator":
            return Locator(self.page, self.selector, index)

        def click(self, **_kwargs: Any) -> None:
            self.page.source_opened = True

        def inner_text(self, **_kwargs: Any) -> str:
            if self.selector == ".cm-line" and self.index is not None:
                return pinescript_lines[self.index]
            return ""

    class FakePage:
        url = "https://www.tradingview.com/script/example/"

        def __init__(self) -> None:
            self.source_opened = False
            self.waits = 0

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]
    page = FakePage()

    pinescript, source_url = service._fetch_tradingview_pinescript_from_rendered_page(  # type: ignore[attr-defined]
        page,
        context=None,
        requested_url="https://www.tradingview.com/script/example/",
    )

    assert pinescript == "\n".join(pinescript_lines)
    assert source_url == "https://www.tradingview.com/script/example/"
    assert progress_messages == [
        "opened TradingView source code view; waiting for PineScript source for https://www.tradingview.com/script/example/",
        "fetched TradingView PineScript source for https://www.tradingview.com/script/example/",
    ]


def test_tradingview_pinescript_fetch_reports_existing_source_on_current_page() -> None:
    pinescript_lines = [
        "//@version=5",
        "indicator(\"Existing\")",
        "value = ta.ema(close, 20)",
        "plot(value)",
    ]

    class Locator:
        def __init__(self, selector: str, index: int | None = None) -> None:
            self.selector = selector
            self.index = index

        def count(self) -> int:
            return len(pinescript_lines) if self.selector == ".cm-line" else 0

        def nth(self, index: int) -> "Locator":
            return Locator(self.selector, index)

        def inner_text(self, **_kwargs: Any) -> str:
            if self.selector == ".cm-line" and self.index is not None:
                return pinescript_lines[self.index]
            return ""

    class FakePage:
        url = "https://www.tradingview.com/script/existing/"

        def locator(self, selector: str) -> Locator:
            return Locator(selector)

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]

    pinescript, source_url = service._fetch_tradingview_pinescript_from_rendered_page(  # type: ignore[attr-defined]
        FakePage(),
        context=None,
        requested_url="https://www.tradingview.com/script/existing/",
    )

    assert pinescript == "\n".join(pinescript_lines)
    assert source_url == "https://www.tradingview.com/script/existing/"
    assert progress_messages == [
        "fetched TradingView PineScript source from current page for https://www.tradingview.com/script/existing/"
    ]


def test_tradingview_pinescript_fetch_clicks_code_control_span() -> None:
    pinescript_lines = [
        "//@version=5",
        "indicator(\"Adaptive SR\")",
        "basis = ta.sma(close, 20)",
        "plot(basis)",
    ]

    class Locator:
        def __init__(self, page: "FakePage", selector: str, index: int | None = None) -> None:
            self.page = page
            self.selector = selector
            self.index = index

        @property
        def first(self) -> "Locator":
            return Locator(self.page, self.selector, 0)

        def count(self) -> int:
            if self.selector == "#code > span":
                return 1
            if self.selector == ".cm-line" and self.page.source_opened:
                return len(pinescript_lines)
            return 0

        def nth(self, index: int) -> "Locator":
            return Locator(self.page, self.selector, index)

        def click(self, **_kwargs: Any) -> None:
            self.page.source_opened = True

        def inner_text(self, **_kwargs: Any) -> str:
            if self.selector == ".cm-line" and self.index is not None:
                return pinescript_lines[self.index]
            return ""

    class FakePage:
        url = "https://www.tradingview.com/script/example/"

        def __init__(self) -> None:
            self.source_opened = False

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

    service = StudioResearchService(None)  # type: ignore[arg-type]

    pinescript, _source_url = service._fetch_tradingview_pinescript_from_rendered_page(  # type: ignore[attr-defined]
        FakePage(),
        context=None,
        requested_url="https://www.tradingview.com/script/example/",
    )

    assert pinescript == "\n".join(pinescript_lines)


def test_tradingview_pinescript_fetch_waits_for_delayed_source_lines() -> None:
    pinescript_lines = [
        "//@version=5",
        "indicator(\"Delayed\")",
        "value = ta.ema(close, 50)",
        "plot(value)",
    ]

    class Locator:
        def __init__(self, page: "FakePage", selector: str, index: int | None = None) -> None:
            self.page = page
            self.selector = selector
            self.index = index

        @property
        def first(self) -> "Locator":
            return Locator(self.page, self.selector, 0)

        def count(self) -> int:
            if self.selector == "#code > span":
                return 1
            if self.selector == ".cm-line" and self.page.source_opened and self.page.waits >= 3:
                return len(pinescript_lines)
            return 0

        def nth(self, index: int) -> "Locator":
            return Locator(self.page, self.selector, index)

        def click(self, **_kwargs: Any) -> None:
            self.page.source_opened = True

        def inner_text(self, **_kwargs: Any) -> str:
            if self.selector == ".cm-line" and self.index is not None:
                return pinescript_lines[self.index]
            return ""

    class FakePage:
        url = "https://www.tradingview.com/script/delayed/"

        def __init__(self) -> None:
            self.source_opened = False
            self.waits = 0

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

    service = StudioResearchService(None)  # type: ignore[arg-type]
    page = FakePage()

    pinescript, _source_url = service._fetch_tradingview_pinescript_from_rendered_page(  # type: ignore[attr-defined]
        page,
        context=None,
        requested_url="https://www.tradingview.com/script/delayed/",
    )

    assert pinescript == "\n".join(pinescript_lines)
    assert page.waits == 3


def test_tradingview_pinescript_source_click_does_not_use_broad_code_links() -> None:
    class Locator:
        def __init__(self, page: "FakePage", selector: str) -> None:
            self.page = page
            self.selector = selector

        @property
        def first(self) -> "Locator":
            return self

        def count(self) -> int:
            self.page.seen_selectors.append(self.selector)
            return 0

        def click(self, **_kwargs: Any) -> None:
            raise AssertionError("No selector should be clicked")

    class FakePage:
        def __init__(self) -> None:
            self.seen_selectors: list[str] = []

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

    page = FakePage()

    assert StudioResearchService._click_tradingview_source_code_entry(page) is False  # type: ignore[attr-defined]
    assert "a[href*='code' i]" not in page.seen_selectors
    assert "[title*='code' i]" not in page.seen_selectors
    assert "[data-name*='code' i]" not in page.seen_selectors


def test_manual_browser_intervention_recovers_when_current_page_is_closed() -> None:
    class ClosedPage:
        def wait_for_timeout(self, _milliseconds: int) -> None:
            raise RuntimeError("Target page, context or browser has been closed")

    class OpenPage:
        url = "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"

        def __init__(self) -> None:
            self.waits = 0

        def is_closed(self) -> bool:
            return False

        def title(self) -> str:
            return "SMC Confluence + EMA 9/15 + Fib 0.5"

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

    class FakeContext:
        def __init__(self, page: OpenPage) -> None:
            self.pages = [page]

    service = StudioResearchService(None)  # type: ignore[arg-type]
    open_page = OpenPage()
    context = FakeContext(open_page)
    service._best_rendered_text = (  # type: ignore[method-assign]
        lambda _page: "This TradingView idea describes entries, exits, filters, risk management, "
        "trend confirmation, and implementation notes for enough content to pass validation."
    )

    title, body_text, final_url = service._wait_for_manual_rendered_crawl_intervention(  # type: ignore[attr-defined]
        ClosedPage(),
        context=context,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        reason="TradingView anti-bot verification blocked the crawler",
        timeout_seconds=10,
    )

    assert open_page.waits == 1
    assert final_url == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
    assert title == "SMC Confluence + EMA 9/15 + Fib 0.5"
    assert body_text.startswith("This TradingView idea describes")


def test_manual_browser_intervention_opens_new_page_and_continues_crawl() -> None:
    class ClosedPage:
        def wait_for_timeout(self, _milliseconds: int) -> None:
            raise RuntimeError("Page.wait_for_timeout: Target page, context or browser has been closed")

    class FakeMouse:
        def __init__(self) -> None:
            self.wheels = 0

        def wheel(self, _delta_x: int, _delta_y: int) -> None:
            self.wheels += 1

    class NewPage:
        def __init__(self) -> None:
            self.goto_calls: list[str] = []
            self.waits = 0
            self.mouse = FakeMouse()

        @property
        def url(self) -> str:
            return self.goto_calls[-1] if self.goto_calls else "about:blank"

        def title(self) -> str:
            return "Adaptive Support Resistance Pro Signals"

        def wait_for_timeout(self, _milliseconds: int) -> None:
            self.waits += 1

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_calls.append(url)

    class FakeContext:
        pages: list[Any] = []

        def __init__(self) -> None:
            self.new_page_calls = 0
            self.page = NewPage()

        def new_page(self) -> NewPage:
            self.new_page_calls += 1
            return self.page

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]
    context = FakeContext()
    service._best_rendered_text = (  # type: ignore[method-assign]
        lambda _page: "This TradingView idea describes adaptive support resistance signals, entries, exits, filters, "
        "risk management, trend confirmation, and implementation notes for enough content to pass validation."
    )

    title, body_text, final_url = service._wait_for_manual_rendered_crawl_intervention(  # type: ignore[attr-defined]
        ClosedPage(),
        context=context,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
        reason="TradingView anti-bot verification blocked the crawler",
        timeout_seconds=10,
    )

    assert context.new_page_calls == 1
    assert context.page.goto_calls == ["https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/"]
    assert context.page.mouse.wheels == 0
    assert final_url == "https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/"
    assert title == "Adaptive Support Resistance Pro Signals"
    assert body_text.startswith("This TradingView idea describes")
    assert progress_messages == [
        "manual browser intervention required for https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/: TradingView anti-bot verification blocked the crawler",
        "TradingView opened an unexpected page; opening a new tab for https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/: manual browser page was closed",
        "reloaded crawl page in a new tab for https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
        "reopened browser page for https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
        "manual browser intervention completed for https://www.tradingview.com/script/fbWUmZpH-Adaptive-Support-Resistance-Pro-Signals/",
    ]


def test_manual_browser_intervention_retries_requested_url_from_support_page() -> None:
    class SupportThenRecoveredPage:
        def __init__(self) -> None:
            self.goto_calls: list[str] = []
            self.recovered = False

        @property
        def url(self) -> str:
            if self.recovered:
                return "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
            return "https://www.tradingview.com/support/solutions/43000529348-i-see-the-page-was-not-found/"

        def title(self) -> str:
            return "SMC Confluence + EMA 9/15 + Fib 0.5" if self.recovered else "Help Center and Support"

        def set_default_timeout(self, _value: int) -> None:
            return None

        def route(self, _pattern: str, _handler: Any) -> None:
            return None

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_calls.append(url)
            self.recovered = True

    class FakeContext:
        def __init__(self) -> None:
            self.pages: list[Any] = []
            self.new_page_calls = 0
            self.recovered_page = SupportThenRecoveredPage()

        def new_page(self) -> SupportThenRecoveredPage:
            self.new_page_calls += 1
            return self.recovered_page

    service = StudioResearchService(None)  # type: ignore[arg-type]
    page = SupportThenRecoveredPage()
    context = FakeContext()
    service._best_rendered_text = (  # type: ignore[method-assign]
        lambda fake_page: (
            "This TradingView idea describes entries, exits, filters, risk management, "
            "trend confirmation, and implementation notes for enough content to pass validation."
            if fake_page.recovered
            else "This isn't the page you're looking for."
        )
    )

    title, body_text, final_url = service._wait_for_manual_rendered_crawl_intervention(  # type: ignore[attr-defined]
        page,
        context=context,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        reason="TradingView returned a help/not-found page instead of the requested idea page",
        timeout_seconds=10,
    )

    assert page.goto_calls == []
    assert context.new_page_calls == 1
    assert context.recovered_page.goto_calls == ["https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"]
    assert final_url == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
    assert title == "SMC Confluence + EMA 9/15 + Fib 0.5"
    assert body_text.startswith("This TradingView idea describes")


def test_tradingview_support_page_reload_in_new_tab_reports_automatic_progress() -> None:
    class RecoveredPage:
        def __init__(self) -> None:
            self.goto_calls: list[str] = []
            self.timeout = None
            self.route_calls = 0

        @property
        def url(self) -> str:
            return self.goto_calls[-1] if self.goto_calls else "about:blank"

        def set_default_timeout(self, value: int) -> None:
            self.timeout = value

        def route(self, _pattern: str, _handler: Any) -> None:
            self.route_calls += 1

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_calls.append(url)

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

        def title(self) -> str:
            return "SMC Confluence + EMA 9/15 + Fib 0.5"

    class FakeContext:
        def __init__(self) -> None:
            self.page = RecoveredPage()

        def new_page(self) -> RecoveredPage:
            return self.page

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]
    service._best_rendered_text = (  # type: ignore[method-assign]
        lambda _page: "This TradingView idea describes entries, exits, filters, risk management, "
        "trend confirmation, and implementation notes for enough content to pass validation."
    )

    result = service._reload_rendered_crawl_page_in_new_tab(  # type: ignore[attr-defined]
        FakeContext(),
        source_type="tradingview",
        requested_url="https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
        reason="TradingView returned a help/not-found page instead of the requested idea page",
    )

    assert result is not None
    page, title, body_text, final_url = result
    assert page.timeout == 5000
    assert page.route_calls == 0
    assert page.goto_calls == ["https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"]
    assert final_url == "https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/"
    assert title == "SMC Confluence + EMA 9/15 + Fib 0.5"
    assert body_text.startswith("This TradingView idea describes")
    assert progress_messages == [
        "TradingView opened an unexpected page; opening a new tab for https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/: TradingView returned a help/not-found page instead of the requested idea page",
        "reloaded crawl page in a new tab for https://www.tradingview.com/script/bAznNgaR-SMC-Confluence-EMA-9-15-Fib-0-5/",
    ]


def test_tradingview_new_tab_reload_timeout_closes_page_without_error() -> None:
    class TimeoutPage:
        def __init__(self) -> None:
            self.closed = False
            self.goto_calls: list[str] = []

        def set_default_timeout(self, _value: int) -> None:
            return None

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.goto_calls.append(url)
            raise PlaywrightTimeoutError("Page.goto: Timeout 30000ms exceeded.")

        def is_closed(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

    class FakeContext:
        def __init__(self) -> None:
            self.page = TimeoutPage()

        def new_page(self) -> TimeoutPage:
            return self.page

    service = StudioResearchService(None)  # type: ignore[arg-type]
    progress_messages: list[str] = []
    service._crawl_progress_local.callback = progress_messages.append  # type: ignore[attr-defined]
    context = FakeContext()

    result = service._reload_rendered_crawl_page_in_new_tab(  # type: ignore[attr-defined]
        context,
        source_type="tradingview",
        requested_url="https://www.tradingview.com/v/WhBzgfDu/",
        reason="TradingView returned a help/not-found page instead of the requested idea page",
    )

    assert result is None
    assert context.page.closed is True
    assert context.page.goto_calls == ["https://www.tradingview.com/v/WhBzgfDu/"]
    assert progress_messages == [
        "TradingView opened an unexpected page; opening a new tab for https://www.tradingview.com/v/WhBzgfDu/: TradingView returned a help/not-found page instead of the requested idea page",
        "timed out reloading TradingView crawl page in a new tab for https://www.tradingview.com/v/WhBzgfDu/; waiting for manual browser intervention",
    ]


def test_youtube_subtitle_download_uses_ytdlp_auto_subtitle_command() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    args = service._youtube_subtitle_args(  # type: ignore[attr-defined]
        "yt-dlp",
        "/tmp/subtitle",
        "https://www.youtube.com/watch?v=abc&list=playlist",
        "en-orig",
    )

    assert args[0] == "yt-dlp"
    assert "--cookies-from-browser" not in args
    assert "--ignore-no-formats-error" in args
    assert "--write-auto-subs" in args
    sub_langs = args[args.index("--sub-langs") + 1]
    assert sub_langs == "en-orig"
    assert "," not in sub_langs
    assert "*" not in sub_langs
    assert args[args.index("--sub-format") + 1] == "srt/vtt/best"
    assert args[-1] == "https://www.youtube.com/watch?v=abc&list=playlist"


def test_youtube_subtitle_language_selection_uses_original_video_language() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]

    english = service._youtube_target_subtitle_lang_from_metadata(  # type: ignore[attr-defined]
        {
            "automatic_captions": {
                "en-orig": [],
                "en": [],
                "zh-Hans": [],
            }
        }
    )
    chinese = service._youtube_target_subtitle_lang_from_metadata(  # type: ignore[attr-defined]
        {
            "automatic_captions": {
                "zh-Hans-orig": [],
                "zh-Hans": [],
                "en": [],
            }
        }
    )
    other = service._youtube_target_subtitle_lang_from_metadata(  # type: ignore[attr-defined]
        {
            "language": "ja",
            "automatic_captions": {
                "ja-orig": [],
                "en": [],
                "zh-Hans": [],
            },
        }
    )

    assert english == "en-orig"
    assert chinese == "zh-Hans-orig"
    assert other == "en"


def test_youtube_subtitle_selection_prefers_english_when_multiple_files_exist(tmp_path: Any) -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    (tmp_path / "subtitle.zh-Hans.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nChinese subtitle.\n",
        encoding="utf-8",
    )
    (tmp_path / "subtitle.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nEnglish subtitle.\n",
        encoding="utf-8",
    )

    subtitle = service._subtitle_from_download_dir(tmp_path)  # type: ignore[attr-defined]

    assert subtitle == {
        "text": "English subtitle.",
        "language": "en",
        "format": "srt",
    }


def test_youtube_subtitle_command_display_quotes_url() -> None:
    service = StudioResearchService(None)  # type: ignore[arg-type]
    args = service._youtube_subtitle_args(  # type: ignore[attr-defined]
        "yt-dlp",
        "/tmp/studio-youtube-subs-test/subtitle",
        "https://www.youtube.com/watch?v=abc&list=playlist",
        "en",
    )

    command_display = service._youtube_subtitle_command_display(args)  # type: ignore[attr-defined]

    assert command_display.endswith('"https://www.youtube.com/watch?v=abc&list=playlist"')
    assert " https://www.youtube.com/watch?v=abc&list=playlist" not in command_display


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
