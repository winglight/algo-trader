"""Use cases for Strategy Studio research automation."""

from __future__ import annotations

import hashlib
import html
import re
import asyncio
import json
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse
from uuid import uuid4

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError:  # pragma: no cover - depends on service image extras
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment]
    sync_playwright = None

from src.common.risk_ee_spec import (
    build_default_order_spec,
    build_minimal_risk_management_spec,
    build_percent_exit_engine_spec,
)
from src.common.strategy_semantics import SignalRuleEngineDslError, compile_signal_rule_engine_config
from src.common.workflow_runtime.signal_feature_contract import available_signal_rule_features
from src.llm import LlmService

from .cloud_credits import cloud_credit_context, report_credit_terminal_failure, report_llm_token_usage
from .research_repository import StudioResearchRepository
from .research_schemas import (
    StudioResearchActionRequest,
    StudioResearchBatchRunSummary,
    StudioResearchCollectRunRequest,
    StudioResearchCollectRunSummary,
    StudioResearchRunHistoryItem,
    StudioResearchGenerateWorkflowRequest,
    StudioResearchGenerateWorkflowResponse,
    StudioResearchInputRequest,
    StudioResearchManualSourceRequest,
    StudioResearchSettings,
    StudioResearchSourceSummary,
)
from .schemas import StrategyStudioWorkflowDefinition
from .notification_channels import STUDIO_NOTIFICATIONS_REDIS_CHANNEL

_DEFAULT_COLLECT_URLS: dict[str, list[str]] = {
    "github": ["https://github.com/search?q=trading+strategy+language%3APython&type=repositories&s=updated&o=desc"],
    "youtube": ["https://www.youtube.com/results?search_query=trading+strategy+indicator"],
    "reddit": ["https://www.reddit.com/r/algotrading/.rss"],
    "tradingview": ["https://www.tradingview.com/scripts/?script_type=indicators"],
}
_YOUTUBE_CAPTION_COMMANDS = ("yt-dlp",)
_YOUTUBE_COMMAND_ENV_VARS = (
    "STRATEGY_STUDIO_YT_DLP_PATH",
    "STRATEGY_STUDIO_YT_DLP_DIR",
    "YT_DLP_PATH",
    "YT_DLP_DIR",
)
_YOUTUBE_DEFAULT_SUBTITLE_LANG = "en"
_YOUTUBE_ENGLISH_SUBTITLE_PRIORITY = ("en-orig", "en")
_YOUTUBE_CHINESE_SUBTITLE_PRIORITY = ("zh-Hans-orig", "zh-Hant-orig", "zh-orig", "zh-Hans", "zh-Hant", "zh-CN", "zh-TW", "zh")
_RESEARCH_EVENT_CHANNEL = "strategy_studio.research"
LOGGER = logging.getLogger(__name__)


def _collect_run_response_payload(payload: dict[str, Any]) -> dict[str, Any]:
    response = dict(payload)
    response.pop("tenantId", None)
    response.pop("contextId", None)
    response.pop("workspaceId", None)
    response.pop("workspace_id", None)
    response.pop("userId", None)
    return response


def _batch_run_summary_payload(payload: dict[str, Any]) -> dict[str, Any]:
    response = dict(payload)
    response.pop("contextId", None)
    response.pop("workspaceId", None)
    response.pop("workspace_id", None)
    # Ordering is a backend responsibility: the complete persisted run is
    # ordered before it is sent to clients, rather than sorting a browser slice.
    for field, timestamp_field in (("evaluationResults", "completedAt"), ("errors", "timestamp")):
        items = response.get(field)
        if isinstance(items, list):
            response[field] = sorted(
                (dict(item) for item in items if isinstance(item, dict)),
                key=lambda item: str(item.get(timestamp_field) or ""),
                reverse=True,
            )
    return response


def _batch_evaluation_log_timestamp(logs: Any, source_id: str) -> str | None:
    """Return the timestamp from this source's batch evaluation log entry."""
    if not source_id or not isinstance(logs, list):
        return None
    marker = f"{source_id}: evaluating idea"
    for raw_log in reversed(logs):
        log = str(raw_log or "").strip()
        if marker not in log:
            continue
        timestamp, _, _message = log.partition(" ")
        return timestamp or None
    return None


class ResearchEvaluationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: str,
        llm_log_id: str | None = None,
        duration_ms: float | None = None,
        timeout_seconds: int | None = None,
        model: str | None = None,
        credit_usage: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.llm_log_id = llm_log_id
        self.duration_ms = duration_ms
        self.timeout_seconds = timeout_seconds
        self.model = model
        self.credit_usage = credit_usage


class _ResearchBatchRateLimitPause(RuntimeError):
    def __init__(self, retry_after_seconds: int, retry_at: datetime, reason: str) -> None:
        super().__init__(reason)
        self.retry_after_seconds = retry_after_seconds
        self.retry_at = retry_at
        self.reason = reason


class StudioResearchService:
    def __init__(
        self,
        repository: StudioResearchRepository,
        *,
        llm_service: LlmService | None = None,
        studio_service: Any | None = None,
        publisher: Any | None = None,
        notification_manager: Any | None = None,
        research_event_channel: str = _RESEARCH_EVENT_CHANNEL,
        tenant_id: str = "public-cloud",
        user_id: str | None = "guest",
        cloud_platform_url: str | None = None,
        cloud_service_shared_secret: str | None = None,
    ) -> None:
        self._repository = repository
        self._llm_service = llm_service
        self._studio_service = studio_service
        self._publisher = publisher
        self._notification_manager = notification_manager
        self._research_event_channel = research_event_channel
        self._tenant_id = tenant_id
        self._user_id = user_id
        self._cloud_platform_url = cloud_platform_url
        self._cloud_service_shared_secret = cloud_service_shared_secret
        self._crawl_tasks: set[asyncio.Task[None]] = set()
        self._crawl_run_tasks: dict[str, asyncio.Task[None]] = {}
        self._crawl_run_locks: dict[str, asyncio.Lock] = {}
        self._crawl_progress_local = threading.local()
        self._evaluation_tasks: set[asyncio.Task[None]] = set()
        self._workflow_generation_tasks: dict[str, asyncio.Task[None]] = {}
        self._subtitle_tasks: set[asyncio.Task[None]] = set()
        self._batch_tasks: dict[str, asyncio.Task[None]] = {}

    async def _report_llm_token_usage(
        self,
        *,
        tenant_id: str | None,
        user_id: str | None,
        product: str,
        module: str,
        request_id: str | None,
        result: Any,
        credit_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        context = cloud_credit_context(credit_context)
        return await report_llm_token_usage(
            platform_url=self._cloud_platform_url,
            service_secret=self._cloud_service_shared_secret,
            tenant_id=tenant_id or self._tenant_id,
            user_id=user_id or self._user_id,
            product=product,
            module=module,
            model=getattr(result, "model", None),
            request_id=request_id,
            log_id=getattr(result, "log_id", None),
            token_usage=getattr(result, "token_usage", None),
            credit_reference_id=context.get("originalReferenceId"),
        )

    async def _report_credit_terminal_failure(
        self,
        *,
        worker_context: dict[str, Any] | None,
        status: str,
        product: str,
        run_id: str,
        error: str | None = None,
    ) -> None:
        if not worker_context:
            return
        await report_credit_terminal_failure(
            platform_url=self._cloud_platform_url,
            service_secret=self._cloud_service_shared_secret,
            worker_context=worker_context,
            status=status,
            product=product,
            run_id=run_id,
            error=error,
        )

    @property
    def notification_manager(self) -> Any | None:
        return self._notification_manager

    async def get_settings(self) -> tuple[StudioResearchSettings, str | None]:
        return await self._repository.load_settings(
            tenant_id=self._tenant_id,
            user_id=self._user_id,
        )

    async def save_settings(
        self,
        settings: StudioResearchSettings,
        *,
        updated_by: str | None = None,
    ) -> tuple[StudioResearchSettings, str | None]:
        return await self._repository.save_settings(
            settings,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            updated_by=updated_by,
        )

    async def migrate_guest_resources_to_admin(
        self,
        *,
        target_user_id: str,
        target_tenant_id: str,
    ) -> dict[str, int]:
        normalized_user_id = target_user_id.strip()
        normalized_tenant_id = target_tenant_id.strip()
        if not normalized_user_id or not normalized_tenant_id:
            raise ValueError("target user and tenant are required")
        return await self._repository.migrate_guest_resources_to_admin(
            target_user_id=normalized_user_id,
            target_tenant_id=normalized_tenant_id,
        )

    async def create_manual_source(self, payload: StudioResearchManualSourceRequest) -> StudioResearchSourceSummary:
        return await self.create_manual_source_for_user(payload, owner_user_id=self._user_id or "guest")

    async def create_manual_source_for_user(
        self,
        payload: StudioResearchManualSourceRequest,
        *,
        owner_user_id: str,
    ) -> StudioResearchSourceSummary:
        settings, _ = await self.get_settings()
        content_hash = self._hash_manual_source(payload)
        duplicate = await self._repository.find_source_by_hash(
            content_hash,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        source_id = f"src_{uuid4().hex[:16]}"
        description = payload.description.strip()
        title = (payload.title or "").strip() or description[:80] or "Manual Strategy Idea"
        status = "summary_pending" if settings.manual_entry_auto_evaluate and settings.llm.enabled else "collected"
        source_payload = {
            "source_id": source_id,
            "tenant_id": self._tenant_id,

            "owner_user_id": owner_user_id,
            "source_type": "manual",
            "title": title,
            "url": payload.source_url,
            "author": payload.author,
            "published_at": None,
            "collected_at": datetime.now(UTC).replace(tzinfo=None),
            "raw_content_ref": None,
            "raw_content_hash": content_hash,
            "symbols_mentioned": payload.symbols_mentioned,
            "timeframes_mentioned": payload.timeframes_mentioned,
            "has_code": False,
            "public_code": False,
            "rights_status": payload.rights_status or "user_provided",
            "processing_status": "duplicate" if duplicate and settings.dedup.enabled else status,
            "duplicate_of_source_id": duplicate.get("sourceId") if duplicate and settings.dedup.enabled else None,
            "source": {
                "description": description,
                "contentFormat": payload.content_format,
                "markdown": payload.content_format == "markdown",
                "tags": payload.tags,
                "note": payload.note,
                "manual": True,
            },
        }
        source = await self._repository.create_source(source_payload)
        if settings.manual_entry_auto_evaluate and settings.llm.enabled and not source.get("duplicateOfSourceId"):
            source = (
                await self.enqueue_source_evaluation(
                    source_id,
                    user_id=owner_user_id,
                    owner_user_id=owner_user_id,
                )
            ).model_dump(by_alias=True)
        return await self._source_summary(source)

    async def create_sources_from_input(self, payload: StudioResearchInputRequest) -> list[StudioResearchSourceSummary]:
        return await self.create_sources_from_input_for_user(
            payload,
            owner_user_id=self._user_id or "guest",
            allow_url_batch=True,
        )

    async def create_sources_from_input_for_user(
        self,
        payload: StudioResearchInputRequest,
        *,
        owner_user_id: str,
        allow_url_batch: bool,
    ) -> list[StudioResearchSourceSummary]:
        content = payload.content.strip()
        if not content:
            raise ValueError("Idea content is required")
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        if lines and all(self._is_http_url(line) for line in lines):
            if not allow_url_batch and len(lines) > 1:
                raise ValueError("Batch URL crawl requires Studio Pro")
            settings, _ = await self.get_settings()
            run_id = f"crawl_{uuid4().hex[:16]}"
            sources: list[StudioResearchSourceSummary] = []
            for url in lines:
                source = await self._create_url_placeholder_source(
                    url,
                    settings,
                    crawl_run_id=run_id,
                    owner_user_id=owner_user_id,
                )
                sources.append(source)
            await self._save_crawl_run(
                run_id=run_id,
                items=[
                    {
                        "sourceType": source.source_type,
                        "url": source.url,
                        "title": source.title,
                        "textSummary": None,
                        "sourceId": source.source_id,
                        "status": "queued",
                        "error": None,
                    }
                    for source in sources
                ],
                logs=[f"queued {len(sources)} URL crawl jobs"],
                tenant_id=self._tenant_id,
                user_id=owner_user_id,
            )
            run = await self._repository.get_collect_run(run_id)
            await self._publish_research_event(
                "research.crawl.queued",
                {
                    "runId": run_id,
                    "run": run,
                },
            )
            self._schedule_crawl_run(run_id, [source.source_id for source in sources], user_id=owner_user_id)
            return sources
        first_line, _, remainder = content.partition("\n")
        title = first_line.strip() or "Manual Strategy Idea"
        description = (remainder.strip() or title).strip()
        return [
            await self.create_manual_source_for_user(
                StudioResearchManualSourceRequest(
                    title=title,
                    description=description,
                    contentFormat="markdown",
                ),
                owner_user_id=owner_user_id,
            )
        ]

    async def _create_url_placeholder_source(
        self,
        url: str,
        settings: StudioResearchSettings,
        *,
        crawl_run_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> StudioResearchSourceSummary:
        source_type = self._infer_source_type_from_url(url)
        owner = owner_user_id or self._user_id or "guest"
        source_identity_key = self._source_identity_key(source_type, url)
        if source_identity_key:
            existing = await self._repository.find_source_by_identity_key(
                source_type=source_type,
                source_identity_key=source_identity_key,
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=owner,
            )
        else:
            existing = await self._repository.find_source_by_url(
                url,
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=owner,
            )
        requested_at = datetime.now(UTC).isoformat()
        if existing is not None and settings.dedup.enabled:
            source_id = str(existing.get("sourceId") or "")
            source_json = dict(existing.get("source") or {})
            source_json.update(
                {
                    "contentUrl": url,
                    "collectSourceType": source_type,
                    "crawlStatus": "pending",
                    "crawlRequestedAt": requested_at,
                    "crawlRunId": crawl_run_id,
                    "crawlError": None,
                }
            )
            updated = await self._repository.update_source_payload(source_id, source=source_json)
            await self._repository.update_source_status(source_id, "crawl_pending")
            refreshed = await self._repository.get_source(source_id)
            return await self._source_summary(refreshed or updated or existing)
        source_id = f"src_{uuid4().hex[:16]}"
        content_hash = hashlib.sha256(f"{source_type}\n{url.lower()}".encode("utf-8")).hexdigest()
        source = await self._repository.create_source(
            {
                "source_id": source_id,
                "tenant_id": self._tenant_id,

                "owner_user_id": owner,
                "source_type": source_type,
                "title": self._placeholder_title_from_url(source_type, url),
                "url": url,
                "source_identity_key": source_identity_key,
                "author": None,
                "published_at": None,
                "collected_at": datetime.now(UTC).replace(tzinfo=None),
                "raw_content_ref": url,
                "raw_content_hash": content_hash,
                "symbols_mentioned": [],
                "timeframes_mentioned": [],
                "has_code": False,
                "public_code": source_type == "github",
                "rights_status": "public_summary",
                "processing_status": "crawl_pending",
                "duplicate_of_source_id": None,
                "source": {
                    "description": url,
                    "collected": True,
                    "collectSourceType": source_type,
                    "mediaUrls": [],
                    "contentUrl": url,
                    "crawlStatus": "pending",
                    "crawlRequestedAt": requested_at,
                    "crawlRunId": crawl_run_id,
                    "crawlError": None,
                },
            }
        )
        return await self._source_summary(source)

    async def enqueue_source_crawl(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=tenant_id or self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        source_json = dict(source.get("source") or {})
        url = str(source.get("url") or source_json.get("contentUrl") or "").strip()
        if not self._is_http_url(url):
            raise ValueError("Source URL is required for crawl")
        run_id = f"crawl_{uuid4().hex[:16]}"
        source_json.update(
            {
                "contentUrl": url,
                "crawlStatus": "pending",
                "crawlRequestedAt": datetime.now(UTC).isoformat(),
                "crawlRunId": run_id,
                "crawlError": None,
            }
        )
        updated = await self._repository.update_source_payload(source_id, source=source_json)
        await self._repository.update_source_status(source_id, "crawl_pending")
        run = await self._save_crawl_run(
            run_id=run_id,
            items=[
                {
                    "sourceType": str(source.get("sourceType") or source_json.get("collectSourceType") or "website"),
                    "url": url,
                    "title": str(source.get("title") or url),
                    "textSummary": None,
                    "sourceId": source_id,
                    "status": "queued",
                    "error": None,
                }
            ],
            logs=[f"queued manual crawl for {source_id}"],
            tenant_id=self._tenant_id,
            user_id=user_id or self._user_id or "guest",
        )
        queued_source_row = await self._repository.get_source(source_id)
        queued_source = await self._source_summary(queued_source_row or updated or source)
        await self._publish_research_event(
            "research.crawl.queued",
            {
                "sourceId": source_id,
                "runId": run_id,
                "run": run,
                "source": queued_source.model_dump(by_alias=True),
            },
        )
        self._schedule_crawl_run(run_id, [source_id], tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
        refreshed = await self._repository.get_source(source_id)
        return await self._source_summary(refreshed or updated or source)

    def _schedule_crawl_run(
        self,
        run_id: str,
        source_ids: list[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        source_ids = [source_id for source_id in source_ids if source_id]
        if not source_ids:
            return
        existing = self._crawl_run_tasks.get(run_id)
        if existing is not None and not existing.done():
            return
        try:
            task = asyncio.create_task(
                self._crawl_run_task(run_id, source_ids, tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
            )
        except RuntimeError:
            LOGGER.warning("Skipping research crawl run scheduling outside a running event loop: %s", run_id)
            return
        self._crawl_run_tasks[run_id] = task
        self._crawl_tasks.add(task)

        def _discard(done_task: asyncio.Task[None]) -> None:
            self._crawl_tasks.discard(done_task)
            if self._crawl_run_tasks.get(run_id) is done_task:
                self._crawl_run_tasks.pop(run_id, None)

        task.add_done_callback(_discard)

    async def _crawl_run_task(
        self,
        run_id: str,
        source_ids: list[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        for source_id in source_ids:
            await self._crawl_source_task(
                source_id,
                crawl_run_id=run_id,
                tenant_id=tenant_id,
                user_id=user_id,
                credit_context=credit_context,
            )

    def _schedule_source_crawl(
        self,
        source_id: str,
        crawl_run_id: str | None = None,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        if crawl_run_id:
            self._schedule_crawl_run(crawl_run_id, [source_id], tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
            return
        try:
            task = asyncio.create_task(
                self._crawl_source_task(
                    source_id,
                    crawl_run_id=crawl_run_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    credit_context=credit_context,
                )
            )
        except RuntimeError:
            LOGGER.warning("Skipping research crawl scheduling outside a running event loop: %s", source_id)
            return
        self._crawl_tasks.add(task)
        task.add_done_callback(self._crawl_tasks.discard)

    async def _crawl_source_task(
        self,
        source_id: str,
        *,
        crawl_run_id: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        await self._publish_research_event("research.crawl.started", {"sourceId": source_id})
        source = await self._repository.get_source(source_id)
        if source is None:
            await self._publish_research_event("research.crawl.failed", {"sourceId": source_id, "error": "Source not found"})
            await self._push_task_notification(
                title="Idea crawl failed",
                message=f"Crawl failed for {source_id}: Source not found",
                source_id=source_id,
                event_type="research.crawl.failed",
                level="error",
                metadata={"status": "failed", "error": "Source not found"},
                tenant_id=tenant_id,
                user_id=user_id,
            )
            return
        source_json = dict(source.get("source") or {})
        url = str(source.get("url") or source_json.get("contentUrl") or "").strip()
        run_id = crawl_run_id or str(source_json.get("crawlRunId") or "").strip() or None
        try:
            if not self._is_http_url(url):
                raise ValueError("Source URL is required for crawl")
            await self._repository.update_source_status(source_id, "crawl_running")
            if run_id:
                run = await self._update_crawl_run_item(run_id, source_id, status="running", log=f"started crawl for {source_id}")
                await self._publish_research_event(
                    "research.crawl.running",
                    {
                        "sourceId": source_id,
                        "runId": run_id,
                        "run": run,
                    },
                )
            source_type = self._infer_source_type_from_url(url)
            if source_type == "youtube":
                if run_id:
                    await self._append_crawl_run_log(run_id, source_id, f"fetching YouTube subtitles for {url}")

                async def youtube_progress(message: str) -> None:
                    await self._append_crawl_run_log(run_id, source_id, message)

                candidate = await self._fetch_youtube_subtitle_candidate(
                    source,
                    url,
                    progress_callback=youtube_progress if run_id else None,
                )
            else:
                if run_id:
                    await self._append_crawl_run_log(run_id, source_id, f"opening rendered crawler for {url}")
                progress_callback = None
                if run_id:
                    loop = asyncio.get_running_loop()

                    def progress_callback(message: str) -> None:
                        future = asyncio.run_coroutine_threadsafe(
                            self._append_crawl_run_log(run_id, source_id, message),
                            loop,
                        )

                        def _consume_progress_result(completed: Any) -> None:
                            try:
                                completed.result()
                            except Exception:
                                LOGGER.debug("Failed to publish crawl progress log", exc_info=True)

                        future.add_done_callback(_consume_progress_result)

                def fetch_direct_with_progress() -> dict[str, Any]:
                    previous_callback = getattr(self._crawl_progress_local, "callback", None)
                    self._crawl_progress_local.callback = progress_callback
                    try:
                        return self._fetch_direct_url_candidate(source_type, url)
                    finally:
                        self._crawl_progress_local.callback = previous_callback

                candidate = await asyncio.to_thread(fetch_direct_with_progress)
            if source_type == "github":
                candidate = await asyncio.to_thread(self._enrich_github_candidate_with_readme, candidate)
            updated_source = await self._apply_crawled_candidate(source, source_type, candidate)
            run = None
            if run_id:
                run = await self._update_crawl_run_item(
                    run_id,
                    source_id,
                    status="completed",
                    title=str(updated_source.get("title") or source.get("title") or ""),
                    text_summary=str(candidate.get("summary") or "")[:500],
                    log=f"completed crawl for {source_id}",
                )
            source_summary = await self._source_summary(updated_source)
            await self._publish_research_event(
                "research.crawl.completed",
                {
                    "sourceId": source_id,
                    "runId": run_id,
                    "run": run,
                    "source": source_summary.model_dump(by_alias=True),
                    "sourceType": source_type,
                    "title": updated_source.get("title"),
                },
            )
            await self._push_task_notification(
                title="Idea crawl completed",
                message=f"Crawl completed for {source_id}: {updated_source.get('title') or source_type}",
                source_id=source_id,
                event_type="research.crawl.completed",
                level="info",
                metadata={
                    "status": "completed",
                    "runId": run_id,
                    "sourceType": source_type,
                    "title": updated_source.get("title"),
                    "url": url,
                },
                tenant_id=tenant_id,
                user_id=user_id,
            )
        except Exception as exc:
            LOGGER.exception("Research source crawl failed for %s", source_id)
            source_json = dict(source_json)
            source_json.update(
                {
                    "crawlStatus": "failed",
                    "crawlError": str(exc),
                    "crawlCompletedAt": datetime.now(UTC).isoformat(),
                }
            )
            await self._repository.update_source_payload(source_id, source=source_json)
            await self._repository.update_source_status(source_id, "crawl_failed")
            failed_source = await self._repository.get_source(source_id)
            source_summary = await self._source_summary(failed_source) if failed_source is not None else None
            run = None
            if run_id:
                run = await self._update_crawl_run_item(
                    run_id,
                    source_id,
                    status="failed",
                    error=str(exc),
                    log=f"failed crawl for {source_id}: {exc}",
                )
            await self._publish_research_event(
                "research.crawl.failed",
                {
                    "sourceId": source_id,
                    "runId": run_id,
                    "run": run,
                    "source": source_summary.model_dump(by_alias=True) if source_summary is not None else None,
                    "error": str(exc),
                },
            )
            await self._push_task_notification(
                title="Idea crawl failed",
                message=f"Crawl failed for {source_id}: {str(exc)}",
                source_id=source_id,
                event_type="research.crawl.failed",
                level="error",
                metadata={
                    "status": "failed",
                    "runId": run_id,
                    "url": url,
                    "error": str(exc),
                },
                tenant_id=tenant_id,
                user_id=user_id,
            )
            await self._report_credit_terminal_failure(
                worker_context=credit_context,
                status="failed",
                product="studio_research_crawl",
                run_id=run_id or f"{source_id}:crawl",
                error=str(exc),
            )

    async def _save_crawl_run(
        self,
        *,
        run_id: str,
        items: list[dict[str, Any]],
        logs: list[str],
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC).replace(tzinfo=None)
        run = {
            "runId": run_id,
            "tenantId": tenant_id or self._tenant_id,
            "userId": user_id or self._user_id or "guest",
            "status": "running",
            "startedAt": now,
            "finishedAt": None,
            "sourcesRequested": ["crawl"],
            "totalFound": len(items),
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": items,
            "logs": logs,
        }
        return await self._repository.save_collect_run(run)

    async def _update_crawl_run_item(
        self,
        run_id: str,
        source_id: str,
        *,
        status: str,
        title: str | None = None,
        text_summary: str | None = None,
        error: str | None = None,
        log: str | None = None,
    ) -> dict[str, Any] | None:
        lock = self._crawl_run_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            run = await self._repository.get_collect_run(run_id)
            if run is None:
                return None
            items = [dict(item) for item in run.get("items") or [] if isinstance(item, dict)]
            for item in items:
                if str(item.get("sourceId") or "") != source_id:
                    continue
                item["status"] = status
                if title is not None:
                    item["title"] = title
                if text_summary is not None:
                    item["textSummary"] = text_summary
                if error is not None:
                    item["error"] = error
                elif status in {"running", "completed"}:
                    item["error"] = None
                break
            completed = sum(1 for item in items if item.get("status") == "completed")
            failed = sum(1 for item in items if item.get("status") == "failed")
            pending = sum(1 for item in items if item.get("status") in {"queued", "running"})
            logs = list(run.get("logs") or [])
            if log:
                logs.append(log)
            now = datetime.now(UTC).replace(tzinfo=None)
            run.update(
                {
                    "status": "running" if pending else ("completed" if failed == 0 else "completed_with_errors"),
                    "finishedAt": None if pending else now,
                    "totalFound": len(items),
                    "totalCreated": completed,
                    "totalFailed": failed,
                    "items": items,
                    "logs": logs,
                }
            )
            return await self._repository.save_collect_run(run)

    async def _append_crawl_run_log(self, run_id: str, source_id: str, message: str) -> dict[str, Any] | None:
        lock = self._crawl_run_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            run = await self._repository.get_collect_run(run_id)
            if run is None:
                return None
            logs = list(run.get("logs") or [])
            logs.append(message)
            run["logs"] = logs
            stored = await self._repository.save_collect_run(run)
        LOGGER.info("Research crawl progress for %s/%s: %s", run_id, source_id, message)
        await self._publish_research_event(
            "research.crawl.progress",
            {
                "sourceId": source_id,
                "runId": run_id,
                "run": stored,
                "message": message,
            },
        )
        return stored

    async def _apply_crawled_candidate(
        self,
        source: dict[str, Any],
        source_type: str,
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        source_id = str(source["sourceId"])
        existing_json = dict(source.get("source") or {})
        merged_json = self._candidate_source_payload(source_type, candidate)
        # A successful crawl is authoritative for the rendered description.  In
        # particular, a TradingView retry that finally obtains PineScript must
        # refresh the old description rather than preserving it.
        crawled_description = str(
            candidate.get("summary") or candidate.get("description") or candidate.get("title") or ""
        ).strip()
        merged_json.update(
            {
                "description": crawled_description,
                "crawlStatus": "completed",
                "crawlCompletedAt": datetime.now(UTC).isoformat(),
                "crawlError": None,
            }
        )
        source_json = {**existing_json, **merged_json}
        content_hash = hashlib.sha256(
            "\n".join(
                [
                    source_type,
                    str(candidate.get("url") or source.get("url") or "").strip().lower(),
                    str(candidate.get("title") or "").strip().lower(),
                    str(candidate.get("summary") or "").strip().lower(),
                ]
            ).encode("utf-8")
        ).hexdigest()
        updated = await self._repository.update_source_payload(
            source_id,
            title=str(candidate.get("title") or source.get("title") or "Collected Strategy Idea")[:512],
            raw_content_hash=content_hash,
            has_code=True if candidate.get("pinescript") else None,
            public_code=True if candidate.get("pinescript") else None,
            source=source_json,
        )
        await self._repository.update_source_status(source_id, "collected")
        return updated or source

    async def _publish_research_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._publisher is None:
            return
        event_payload = {
            "eventType": event_type,
            "tenantId": self._tenant_id,

            "timestamp": datetime.now(UTC).isoformat(),
            **payload,
        }
        try:
            await self._publisher.publish(self._research_event_channel, event_payload)
        except Exception:
            LOGGER.exception("Failed to publish research event %s", event_type)

    async def _push_task_notification(
        self,
        *,
        title: str,
        message: str,
        source_id: str,
        event_type: str,
        level: str = "info",
        category: str = "strategy_studio.research",
        metadata: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        manager = self._notification_manager
        if manager is None:
            LOGGER.warning(
                "Research failure notification dropped because notification manager is not configured",
                extra={"source_id": source_id, "event_type": event_type},
            )
            return
        target_tenant_id = tenant_id or self._tenant_id
        target_user_id = user_id or self._user_id
        notification = await manager.push(
            message,
            level=level,
            category=category,
            title=title,
            metadata={
                "event": event_type,
                "sourceId": source_id,
                "tenantId": target_tenant_id,
                "userId": target_user_id,

                **dict(metadata or {}),
            },
        )
        if self._publisher is not None:
            try:
                await self._publisher.publish(STUDIO_NOTIFICATIONS_REDIS_CHANNEL, notification.to_dict())
            except Exception:
                LOGGER.exception("Failed to publish notification event %s", event_type)

    async def list_sources(
        self,
        *,
        status: str | None,
        source_type: str | None,
        query: str | None,
        page: int,
        page_size: int,
        owner_user_id: str | None = None,
    ) -> tuple[list[StudioResearchSourceSummary], int]:
        items, total = await self._repository.list_sources(
            status=status,
            source_type=source_type,
            query=query,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
            page=page,
            page_size=page_size,
        )
        return [await self._source_summary(item) for item in items], total

    async def run_collect(
        self,
        payload: StudioResearchCollectRunRequest,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
        task_type: str = "crawl",
    ) -> StudioResearchCollectRunSummary:
        settings, _ = await self.get_settings()
        allowed = [source for source in (payload.source_types or settings.allowed_sources) if source != "manual"]
        allowed = [source for source in allowed if source in settings.allowed_sources]
        max_sources = max(1, min(int(payload.max_sources or settings.max_sources_per_run or 20), 50))
        started_at = datetime.now(UTC).replace(tzinfo=None)
        run: dict[str, Any] = {
            "runId": f"collect_{uuid4().hex[:16]}",
            "taskType": task_type,
            "status": "running",
            "startedAt": started_at,
            "finishedAt": None,
            "sourcesRequested": allowed,
            "totalFound": 0,
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": [],
            "logs": [f"collect run started for sources: {', '.join(allowed) or 'none'}"],
        }
        await self._repository.save_collect_run(run)
        items: list[dict[str, Any]] = []
        logs: list[str] = list(run["logs"])
        created = 0
        duplicates = 0
        failed = 0
        try:
            for source_type in allowed:
                urls = payload.source_urls.get(source_type) or settings.source_urls.get(source_type) or _DEFAULT_COLLECT_URLS.get(source_type) or []
                if not urls:
                    logs.append(f"{source_type}: no collector URL configured")
                    continue
                source_limit = max(1, max_sources - created - duplicates)
                for url in urls:
                    if created + duplicates >= max_sources:
                        break
                    logs.append(f"{source_type}: fetching {url}")
                    try:
                        candidates = await asyncio.to_thread(self._fetch_collect_candidates, source_type, url, source_limit)
                    except Exception as exc:
                        failed += 1
                        items.append({
                            "sourceType": source_type,
                            "url": url,
                            "title": None,
                            "textSummary": None,
                            "sourceId": None,
                            "status": "failed",
                            "error": str(exc),
                        })
                        logs.append(f"{source_type}: failed {url}: {exc}")
                        continue
                    logs.append(f"{source_type}: found {len(candidates)} candidates from {url}")
                    for candidate in candidates:
                        if created + duplicates >= max_sources:
                            break
                        source_id, status = await self._store_collected_candidate(
                            source_type,
                            candidate,
                            settings.dedup.enabled,
                            owner_user_id=user_id or self._user_id or "guest",
                        )
                        if status == "created":
                            created += 1
                        elif status == "duplicate":
                            duplicates += 1
                        items.append({
                            "sourceType": source_type,
                            "url": candidate.get("url"),
                            "title": candidate.get("title"),
                            "textSummary": candidate.get("summary"),
                            "sourceId": source_id,
                            "status": status,
                            "error": None,
                        })
            status = "completed" if failed == 0 else "completed_with_errors"
        except Exception as exc:
            status = "failed"
            failed += 1
            logs.append(f"collect run failed: {exc}")
        finished_at = datetime.now(UTC).replace(tzinfo=None)
        run.update(
            {
                "status": status,
                "finishedAt": finished_at,
                "totalFound": len(items),
                "totalCreated": created,
                "totalDuplicates": duplicates,
                "totalFailed": failed,
                "items": items,
                "logs": logs,
            }
        )
        stored = await self._repository.save_collect_run(run)
        failed_items = [item for item in items if item.get("status") == "failed"]
        level = "error" if status == "failed" else ("warning" if failed_items else "info")
        title = {
            "failed": "Idea scheduled crawl failed",
            "completed_with_errors": "Idea scheduled crawl completed with errors",
            "completed": "Idea scheduled crawl completed",
        }.get(status, "Idea scheduled crawl finished")
        await self._push_task_notification(
            title=title,
            message=(
                f"{title}: {run['runId']} "
                f"created={created}, duplicates={duplicates}, failed={failed}"
            ),
            source_id=str(run["runId"]),
            event_type="research.collect.failed" if status == "failed" else "research.collect.completed",
            level=level,
            metadata={
                "status": status,
                "runId": run["runId"],
                "totalFound": len(items),
                "totalCreated": created,
                "totalDuplicates": duplicates,
                "totalFailed": failed,
                "failedItems": failed_items,
            },
            tenant_id=tenant_id,
            user_id=user_id,
        )
        if status == "failed":
            await self._report_credit_terminal_failure(
                worker_context=credit_context,
                status="failed",
                product="studio_research_collect",
                run_id=str(run["runId"]),
                error="; ".join(logs[-3:]),
            )
        return StudioResearchCollectRunSummary.model_validate(_collect_run_response_payload(stored))

    async def list_collect_runs(
        self,
        *,
        page: int,
        page_size: int,
        user_id: str | None = None,
    ) -> tuple[list[StudioResearchCollectRunSummary], int]:
        rows, total = await self._repository.list_collect_runs(
            tenant_id=self._tenant_id,
            user_id=user_id,
            page=page,
            page_size=page_size,
        )
        return [StudioResearchCollectRunSummary.model_validate(_collect_run_response_payload(row)) for row in rows], total

    async def list_run_history(
        self,
        *,
        page: int,
        page_size: int,
        user_id: str | None = None,
    ) -> tuple[list[StudioResearchRunHistoryItem], int]:
        rows, total = await self._repository.list_run_history(
            tenant_id=self._tenant_id,
            user_id=user_id,
            page=page,
            page_size=page_size,
        )
        return [self._run_history_item(row["kind"], row["run"]) for row in rows], total

    def _run_history_item(self, kind: str, run: dict[str, Any]) -> StudioResearchRunHistoryItem:
        if kind == "batch":
            initial = dict(run.get("initial") or {})
            total = int(initial.get("totalIdeas") or 0)
            targets = [
                label for key, label in (("needCrawl", "crawl"), ("needEvaluate", "evaluate"), ("needWorkflow", "generate workflows"))
                if int(initial.get(key) or 0) > 0
            ]
            return StudioResearchRunHistoryItem.model_validate({
                "runId": run["runId"], "status": run.get("status") or "queued",
                "startedAt": run.get("startedAt"), "finishedAt": run.get("finishedAt"),
                "taskType": "batch_idea_processing", "taskLabel": "Batch idea processing",
                "targetSummary": f"{total} ideas · {', '.join(targets) or 'no eligible actions'}",
                "targetCount": total,
                "progressSummary": f"{int(dict(run.get('totals') or {}).get('success') or 0)} completed · {int(dict(run.get('totals') or {}).get('failed') or 0)} failed",
            })
        task_type = str(run.get("taskType") or "").strip()
        items = [dict(item) for item in run.get("items") or [] if isinstance(item, dict)]
        source_type = str(items[0].get("sourceType") or "").strip().lower() if items else ""
        if not task_type:
            task_type = "crawl" if str(run.get("runId") or "").startswith("crawl_") or "crawl" in list(run.get("sourcesRequested") or []) else "scheduled_crawl"
        labels = {
            "crawl": "Crawl",
            "scheduled_crawl": "Scheduled crawl",
            "subtitles": "Generate subtitles",
            "pinescript": "Get PineScript",
        }
        task_label = labels.get(task_type, task_type.replace("_", " ").title())
        if task_type == "crawl" and source_type == "youtube":
            task_label = "Crawl YouTube"
        elif task_type == "crawl" and source_type == "tradingview":
            task_label = "Get PineScript"
        titles = [str(item.get("title") or "").strip() for item in items if str(item.get("title") or "").strip()]
        target_count = len(items)
        target_summary = titles[0] if target_count == 1 and titles else f"{target_count} ideas"
        if target_count > 1:
            target_summary = f"{target_count} ideas · {titles[0] if titles else 'batch URL crawl'}"
        completed = sum(item.get("status") == "completed" for item in items)
        running = sum(item.get("status") == "running" for item in items)
        queued = sum(item.get("status") == "queued" for item in items)
        failed = sum(item.get("status") == "failed" for item in items)
        return StudioResearchRunHistoryItem.model_validate({
            "runId": run["runId"], "status": run.get("status") or "queued",
            "startedAt": run.get("startedAt"), "finishedAt": run.get("finishedAt"),
            "taskType": task_type, "taskLabel": task_label,
            "targetSummary": target_summary, "targetCount": target_count,
            "progressSummary": f"{completed} completed · {running} running · {queued} queued · {failed} failed",
            "collectRun": _collect_run_response_payload(run),
        })

    async def latest_batch_run(self, *, user_id: str | None = None) -> StudioResearchBatchRunSummary | None:
        row = await self._repository.latest_batch_run(
            tenant_id=self._tenant_id,
            user_id=user_id,
        )
        if row is not None:
            row = await self._enrich_batch_run_source_titles(row)
        return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(row)) if row is not None else None

    async def list_batch_runs(
        self,
        *,
        page: int,
        page_size: int,
        user_id: str | None = None,
    ) -> tuple[list[StudioResearchBatchRunSummary], int]:
        rows, total = await self._repository.list_batch_runs(
            tenant_id=self._tenant_id,
            user_id=user_id,
            page=page,
            page_size=page_size,
        )
        enriched_rows = [await self._enrich_batch_run_source_titles(row) for row in rows]
        return [StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(row)) for row in enriched_rows], total

    async def _enrich_batch_run_source_titles(self, run: dict[str, Any]) -> dict[str, Any]:
        source_ids: set[str] = set()
        current_source_id = str(run.get("currentSourceId") or "").strip()
        if current_source_id:
            source_ids.add(current_source_id)
        for item in list(run.get("errors") or []):
            error_item = dict(item or {})
            source_id = str(error_item.get("sourceId") or "").strip()
            if source_id and not all(error_item.get(key) for key in ("sourceTitle", "sourceType", "sourceUrl")):
                source_ids.add(source_id)
        sources_by_id: dict[str, dict[str, Any]] = {}
        for source_id in source_ids:
            source = await self._repository.get_source(source_id)
            if source is not None:
                sources_by_id[source_id] = source

        enriched = dict(run)
        if current_source_id and not str(enriched.get("currentSourceTitle") or "").strip():
            current_source = sources_by_id.get(current_source_id)
            if current_source is not None:
                enriched["currentSourceTitle"] = current_source.get("title") or current_source_id

        errors: list[dict[str, Any]] = []
        for item in list(enriched.get("errors") or []):
            error_item = dict(item or {})
            source_id = str(error_item.get("sourceId") or "").strip()
            source = sources_by_id.get(source_id)
            if source is not None:
                source_json = dict(source.get("source") or {})
                error_item["sourceTitle"] = error_item.get("sourceTitle") or source.get("title") or source_id
                error_item["sourceType"] = error_item.get("sourceType") or source.get("sourceType") or source.get("source_type")
                error_item["sourceUrl"] = error_item.get("sourceUrl") or source.get("url") or source_json.get("contentUrl")
            errors.append(error_item)
        enriched["errors"] = errors
        evaluation_results: list[dict[str, Any]] = []
        score_fields = (
            "overallScore",
            "researchValueScore",
            "clarityScore",
            "implementabilityScore",
            "riskScore",
            "overfittingRiskScore",
            "sourceReliabilityScore",
            "studioCompatibilityScore",
        )
        for item in list(enriched.get("evaluationResults") or []):
            result_item = dict(item or {})
            source_id = str(result_item.get("sourceId") or "").strip()
            source = sources_by_id.get(source_id)
            if source is not None:
                result_item["title"] = result_item.get("title") or source.get("title") or source_id
            existing_scores = result_item.get("scores")
            needs_evaluation_enrichment = not result_item.get("completedAt") or not isinstance(existing_scores, dict)
            evaluation = await self._repository.latest_evaluation(source_id) if source_id and needs_evaluation_enrichment else None
            if isinstance(evaluation, dict):
                result_item["completedAt"] = (
                    result_item.get("completedAt")
                    or _batch_evaluation_log_timestamp(enriched.get("logs"), source_id)
                    or evaluation.get("createdAt")
                )
                result_item["recommendedAction"] = result_item.get("recommendedAction") or evaluation.get("recommendedAction")
                result_item["scores"] = {
                    field: evaluation[field]
                    for field in score_fields
                    if isinstance(evaluation.get(field), (int, float))
                }
            evaluation_results.append(result_item)
        enriched["evaluationResults"] = evaluation_results
        return enriched

    async def batch_snapshot(self, *, owner_user_id: str | None = None) -> dict[str, Any]:
        active = await self._repository.latest_batch_run(
            tenant_id=self._tenant_id,
            user_id=owner_user_id or self._user_id or "guest",
        )
        if active is not None and str(active.get("status") or "") in {"queued", "running", "paused"}:
            return {
                "status": str(active.get("status") or "running"),
                "initial": dict(active.get("initial") or {}),
                "totals": dict(active.get("totals") or {}),
            }
        sources = await self._repository.list_sources_for_batch(
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        return {
            "status": "idle",
            "initial": await self._batch_initial_snapshot(sources),
            "totals": {
                "workflowRateOver4": await self._count_sources_with_workflow_rate_over4(sources),
            },
        }

    async def resume_active_batch_run(self) -> None:
        target_user_id = self._user_id or "guest"
        active = await self._repository.latest_batch_run(
            tenant_id=self._tenant_id,
            user_id=target_user_id,
        )
        if active is None:
            return
        if str(active.get("status") or "") not in {"queued", "running", "paused"}:
            return
        run_id = str(active.get("runId") or "").strip()
        if not run_id:
            return
        await self._publish_batch_update(active, event_type="research.batch.resumed")
        self._schedule_batch_run(run_id)

    def _ensure_batch_run_owner(self, run: dict[str, Any], owner_user_id: str | None) -> None:
        if not owner_user_id:
            return
        if str(run.get("userId") or "").strip() != owner_user_id:
            raise KeyError(str(run.get("runId") or ""))

    async def pause_batch_run(self, run_id: str, *, owner_user_id: str | None = None) -> StudioResearchBatchRunSummary:
        run = await self._repository.get_batch_run(run_id)
        if run is None:
            raise KeyError(run_id)
        self._ensure_batch_run_owner(run, owner_user_id)
        if str(run.get("status") or "") not in {"queued", "running"}:
            return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))
        task = self._batch_tasks.get(run_id)
        run["status"] = "paused"
        run["llmPausedUntil"] = None
        run = await self._append_batch_log(run, "batch run paused by user")
        await self._publish_batch_update(run, event_type="research.batch.paused")
        if task is not None and not task.done():
            task.cancel()
        return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))

    async def resume_batch_run(self, run_id: str, *, owner_user_id: str | None = None) -> StudioResearchBatchRunSummary:
        run = await self._repository.get_batch_run(run_id)
        if run is None:
            raise KeyError(run_id)
        self._ensure_batch_run_owner(run, owner_user_id)
        if str(run.get("status") or "") != "paused":
            return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))
        current_source_id = str(run.get("currentSourceId") or "").strip()
        if current_source_id:
            current_source = await self._repository.get_source(current_source_id)
            if current_source is not None:
                run["currentSourceTitle"] = current_source.get("title") or current_source_id
        run["status"] = "queued"
        run["llmPausedUntil"] = None
        run["resumedAt"] = datetime.now(UTC).isoformat()
        run["_batchAllowStatusResume"] = True
        run = await self._append_batch_log(run, "batch run resumed by user")
        await self._publish_batch_update(run, event_type="research.batch.resumed")
        self._schedule_batch_run(run_id)
        return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))

    async def cancel_batch_run(self, run_id: str, *, owner_user_id: str | None = None) -> StudioResearchBatchRunSummary:
        run = await self._repository.get_batch_run(run_id)
        if run is None:
            raise KeyError(run_id)
        self._ensure_batch_run_owner(run, owner_user_id)
        if str(run.get("status") or "") in {"completed", "completed_with_errors", "failed", "canceled"}:
            return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))
        task = self._batch_tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
        run["status"] = "canceled"
        run["finishedAt"] = datetime.now(UTC).replace(tzinfo=None)
        run["currentSourceId"] = None
        run["currentSourceTitle"] = None
        run = await self._append_batch_log(run, "batch run canceled by user")
        await self._publish_batch_update(run, event_type="research.batch.canceled")
        await self._report_credit_terminal_failure(
            worker_context=dict(run.get("cloudCredit") or {}),
            status="cancelled",
            product="studio_research_batch",
            run_id=run_id,
            error=None,
        )
        return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(run))

    async def start_batch_run(
        self,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> StudioResearchBatchRunSummary:
        target_user_id = user_id or self._user_id or "guest"
        active = await self._repository.latest_batch_run(
            tenant_id=self._tenant_id,
            user_id=target_user_id,
        )
        if active and str(active.get("status") or "") in {"queued", "running", "paused"}:
            active_run_id = str(active.get("runId") or "").strip()
            if active_run_id:
                self._schedule_batch_run(active_run_id)
            return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(active))
        sources = await self._repository.list_sources_for_batch(
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=target_user_id,
        )
        now = datetime.now(UTC).replace(tzinfo=None)
        run = {
            "runId": f"idea_batch_{uuid4().hex[:16]}",
            "tenantId": tenant_id or self._tenant_id,

            "userId": target_user_id,
            "status": "queued",
            "startedAt": now,
            "finishedAt": None,
            "currentSourceId": None,
            "llmPausedUntil": None,
            "initial": await self._batch_initial_snapshot(sources),
            "totals": {
                "success": 0,
                "failed": 0,
                "crawled": 0,
                "evaluated": 0,
                "workflowGenerated": 0,
                "rejected": 0,
                "workflowRateOver4": await self._count_sources_with_workflow_rate_over4(sources),
            },
            "evaluationResults": [],
            "errors": [],
            "logs": [f"{self._format_batch_log_time()} queued batch run with {len(sources)} ideas"],
            "cloudCredit": dict(credit_context or {}),
        }
        stored = await self._save_batch_run(run)
        await self._publish_batch_update(stored, event_type="research.batch.queued")
        self._schedule_batch_run(str(stored["runId"]))
        return StudioResearchBatchRunSummary.model_validate(_batch_run_summary_payload(stored))

    def _schedule_batch_run(self, run_id: str) -> None:
        existing = self._batch_tasks.get(run_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._run_batch_task(run_id))
        self._batch_tasks[run_id] = task
        task.add_done_callback(lambda _task: self._batch_tasks.pop(run_id, None))

    async def _run_batch_task(self, run_id: str) -> None:
        run = await self._repository.get_batch_run(run_id)
        if run is None:
            return
        try:
            paused_until = self._parse_batch_datetime(run.get("llmPausedUntil"))
            if str(run.get("status") or "") == "paused" and paused_until is not None:
                remaining = (paused_until - datetime.now(UTC)).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(max(1, int(remaining)))
            if str(run.get("status") or "") == "paused":
                run = await self._wait_if_batch_paused_or_stop(run_id, run)
                if str(run.get("status") or "") == "canceled":
                    return
            run["status"] = "running"
            run = await self._append_batch_log(run, "batch run started")
            sources = await self._repository.list_sources_for_batch(
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=str(run.get("userId") or "").strip() or None,
            )
            for source in sources:
                run = await self._wait_if_batch_paused_or_stop(run_id, run)
                if str(run.get("status") or "") == "canceled":
                    return
                source_id = str(source.get("sourceId") or "")
                if not source_id:
                    continue
                run["currentSourceId"] = source_id
                run["currentSourceTitle"] = source.get("title") or source_id
                run = await self._save_batch_run(run)
                await self._publish_batch_update(run, event_type="research.batch.progress")
                try:
                    run = await self._process_batch_source(run, source_id)
                except _ResearchBatchRateLimitPause as pause:
                    run["status"] = "paused"
                    run["llmPausedUntil"] = pause.retry_at.replace(tzinfo=None)
                    run = await self._append_batch_log(
                        run,
                        f"LLM rate limited; paused until {pause.retry_at.isoformat()} ({pause.reason})",
                    )
                    await asyncio.sleep(max(1, pause.retry_after_seconds))
                    run["status"] = "running"
                    run["llmPausedUntil"] = None
                    run = await self._append_batch_log(run, "LLM pause ended; continuing batch")
                    try:
                        run = await self._process_batch_source(run, source_id)
                    except Exception as exc:  # noqa: BLE001
                        run = await self._record_batch_error(run, source_id, "retry_after_rate_limit", exc)
                except Exception as exc:  # noqa: BLE001
                    run = await self._record_batch_error(run, source_id, "process_source", exc)
            latest_sources = await self._repository.list_sources_for_batch(
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=str(run.get("userId") or "").strip() or None,
            )
            run["status"] = "completed" if not run.get("errors") else "completed_with_errors"
            run["finishedAt"] = datetime.now(UTC).replace(tzinfo=None)
            run["currentSourceId"] = None
            run["currentSourceTitle"] = None
            run["initial"] = {**dict(run.get("initial") or {}), "finalTotalIdeas": len(latest_sources)}
            totals = dict(run.get("totals") or {})
            totals["workflowRateOver4"] = await self._count_sources_with_workflow_rate_over4(latest_sources)
            run["totals"] = totals
            run = await self._append_batch_log(run, f"batch run finished: {run['status']}")
            await self._push_task_notification(
                title="Idea batch processing completed" if run["status"] == "completed" else "Idea batch processing completed with errors",
                message=(
                    f"Idea batch {run_id} finished: success={totals.get('success', 0)}, "
                    f"failed={totals.get('failed', 0)}"
                ),
                source_id=run_id,
                event_type="research.batch.completed",
                level="info" if run["status"] == "completed" else "warning",
                metadata={"status": run["status"], "runId": run_id, "totals": totals},
                tenant_id=str(run.get("tenantId") or self._tenant_id),
                user_id=str(run.get("userId") or self._user_id or "guest"),
            )
            run = await self._save_batch_run(run)
            await self._publish_batch_update(run, event_type="research.batch.completed")
        except asyncio.CancelledError:
            latest = await self._repository.get_batch_run(run_id)
            if latest is not None and str(latest.get("status") or "") in {"paused", "canceled"}:
                await self._publish_batch_update(latest, event_type=f"research.batch.{latest.get('status')}")
                return
            raise
        except Exception as exc:  # noqa: BLE001
            run["status"] = "failed"
            run["finishedAt"] = datetime.now(UTC).replace(tzinfo=None)
            run = await self._record_batch_error(run, str(run.get("currentSourceId") or ""), "batch", exc)
            await self._push_task_notification(
                title="Idea batch processing failed",
                message=f"Idea batch {run_id} failed: {exc}",
                source_id=run_id,
                event_type="research.batch.failed",
                level="error",
                metadata={"status": "failed", "runId": run_id, "error": str(exc)},
                tenant_id=str(run.get("tenantId") or self._tenant_id),
                user_id=str(run.get("userId") or self._user_id or "guest"),
            )
            run = await self._save_batch_run(run)
            await self._publish_batch_update(run, event_type="research.batch.failed")
            await self._report_credit_terminal_failure(
                worker_context=dict(run.get("cloudCredit") or {}),
                status="failed",
                product="studio_research_batch",
                run_id=run_id,
                error=str(exc),
            )

    async def _wait_if_batch_paused_or_stop(self, run_id: str, run: dict[str, Any]) -> dict[str, Any]:
        while True:
            latest = await self._repository.get_batch_run(run_id)
            if latest is None:
                return run
            latest_status = str(latest.get("status") or "")
            if latest_status == "canceled":
                return latest
            if latest_status != "paused":
                if latest_status in {"queued", "running"} and str(run.get("status") or "") != "running":
                    latest["status"] = "running"
                    latest = await self._append_batch_log(latest, "batch run resumed")
                return latest
            await asyncio.sleep(5)

    async def get_source(
        self,
        source_id: str,
        *,
        owner_user_id: str | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        if source.get("sourceType") == "github":
            source = await self._maybe_enrich_github_readme(source)
        return await self._source_summary(source)

    async def _process_batch_source(self, run: dict[str, Any], source_id: str) -> dict[str, Any]:
        source = await self._repository.get_source(source_id)
        if source is None:
            return await self._record_batch_error(run, source_id, "load_source", "Source not found")
        if self._should_batch_crawl(source):
            run["_batchCurrentOperation"] = "crawl_source"
            run = await self._append_batch_log(run, f"{source_id}: crawling source")
            await self._crawl_source_task(
                source_id,
                tenant_id=str(run.get("tenantId") or self._tenant_id),
                user_id=str(run.get("userId") or self._user_id or "guest"),
            )
            source = await self._repository.get_source(source_id) or source
            source_json = dict(source.get("source") or {})
            crawl_error = str(source_json.get("crawlError") or "").strip()
            crawl_status = str(source.get("processingStatus") or source.get("processing_status") or "").strip()
            if crawl_status == "crawl_failed" or crawl_error:
                return await self._record_batch_error(
                    run,
                    source_id,
                    "crawl_source",
                    crawl_error or "Rendered crawl failed without a result",
                )
            self._increment_batch_total(run, "crawled")
        if self._should_batch_evaluate(source):
            run["_batchCurrentOperation"] = "evaluate_source"
            run = await self._append_batch_log(run, f"{source_id}: evaluating idea")
            try:
                evaluation = await self.evaluate_source(source_id)
            except Exception as exc:  # noqa: BLE001
                pause = self._batch_rate_limit_pause(exc)
                if pause is not None:
                    raise pause from exc
                raise
            self._increment_batch_total(run, "evaluated")
            run.setdefault("evaluationResults", []).append(
                {
                    "sourceId": source_id,
                    "title": source.get("title"),
                    "recommendedAction": evaluation.get("recommendedAction"),
                    "completedAt": datetime.now(UTC).isoformat(),
                    "scores": {
                        key: evaluation.get(key)
                        for key in (
                            "overallScore",
                            "researchValueScore",
                            "clarityScore",
                            "implementabilityScore",
                            "riskScore",
                            "overfittingRiskScore",
                            "sourceReliabilityScore",
                            "studioCompatibilityScore",
                        )
                        if isinstance(evaluation.get(key), (int, float))
                    },
                }
            )
            if not self._evaluation_requires_workflow(evaluation):
                await self.apply_action(
                    source_id,
                    StudioResearchActionRequest(
                        actionType="reject",
                        note="Automatically rejected by idea batch processing; no workflow generation required.",
                        metadata={
                            "source": "research_batch",
                            "batchRunId": run.get("runId"),
                            "evaluationId": evaluation.get("evaluationId"),
                        },
                    ),
                    user_id=str(run.get("userId") or self._user_id or "guest"),
                )
                await self._repository.update_source_status(source_id, "reject")
                self._increment_batch_total(run, "rejected")
                self._increment_batch_total(run, "success")
                return await self._append_batch_log(run, f"{source_id}: rejected after evaluation")
            source = await self._repository.get_source(source_id) or source
        if self._should_batch_generate_workflow(source):
            run["_batchCurrentOperation"] = "generate_workflow"
            run = await self._append_batch_log(run, f"{source_id}: generating workflow")
            try:
                result = await self.generate_workflow(
                    source_id,
                    StudioResearchGenerateWorkflowRequest(),
                    user_id=str(run.get("userId") or self._user_id or "guest"),
                )
            except Exception as exc:  # noqa: BLE001
                pause = self._batch_rate_limit_pause(exc)
                if pause is not None:
                    raise pause from exc
                raise
            self._increment_batch_total(run, "workflowGenerated")
            self._increment_batch_total(run, "success")
            rate = getattr(result.workflow, "rate", None)
            if isinstance(rate, (int, float)) and rate > 4:
                totals = dict(run.get("totals") or {})
                totals["workflowRateOver4"] = int(totals.get("workflowRateOver4") or 0) + 1
                run["totals"] = totals
            return await self._append_batch_log(run, f"{source_id}: workflow generated {result.workflow.workflow_id}")
        self._increment_batch_total(run, "success")
        return await self._append_batch_log(
            run,
            f"{source_id}: skipped — already evaluated and no workflow action is required",
        )

    async def _batch_initial_snapshot(self, sources: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "totalIdeas": len(sources),
            "needCrawl": sum(1 for source in sources if self._should_batch_crawl(source)),
            "needEvaluate": sum(1 for source in sources if self._should_batch_evaluate(source)),
            "needWorkflow": sum(1 for source in sources if self._should_batch_generate_workflow(source)),
            "workflowRateOver4": await self._count_sources_with_workflow_rate_over4(sources),
        }

    def _should_batch_crawl(self, source: dict[str, Any]) -> bool:
        source_json = dict(source.get("source") or {})
        url = str(source.get("url") or source_json.get("contentUrl") or "").strip()
        if not self._is_http_url(url):
            return False
        status = str(source.get("processingStatus") or source.get("processing_status") or "").strip()
        crawl_status = str(source_json.get("crawlStatus") or "").strip()
        description = str(source_json.get("description") or "").strip()
        pinescript = str(source_json.get("pinescript") or "").strip()
        subtitles = str(source_json.get("subtitleText") or "").strip()
        source_type = str(source.get("sourceType") or source.get("source_type") or "").strip().lower()
        if status in {"crawl_pending", "crawl_failed"} or crawl_status in {"pending", "failed"}:
            return True
        if source_type == "tradingview" and not pinescript:
            return True
        if source_type == "youtube" and not subtitles:
            return True
        return not description or description == url

    @staticmethod
    def _should_batch_evaluate(source: dict[str, Any]) -> bool:
        status = str(source.get("processingStatus") or source.get("processing_status") or "").strip()
        if status in {"duplicate", "reject", "user_reject", "workflow_generated", "workflow_generation_running"}:
            return False
        return not isinstance(source.get("latestEvaluation"), dict)

    def _should_batch_generate_workflow(self, source: dict[str, Any]) -> bool:
        if self._linked_id_from_source_payload(source):
            return False
        evaluation = source.get("latestEvaluation") if isinstance(source.get("latestEvaluation"), dict) else None
        return bool(evaluation and self._evaluation_requires_workflow(evaluation))

    async def _count_sources_with_workflow_rate_over4(self, sources: list[dict[str, Any]]) -> int:
        service = self._studio_service
        if service is None:
            return 0
        count = 0
        for source in sources:
            workflow_id = self._linked_id_from_source_payload(source)
            if not workflow_id:
                continue
            try:
                detail = service.get_workflow(workflow_id)
            except Exception:
                continue
            rate = getattr(detail.workflow, "rate", None)
            if isinstance(rate, (int, float)) and rate > 4:
                count += 1
        return count

    @staticmethod
    def _linked_id_from_source_payload(source: dict[str, Any]) -> str | None:
        source_json = dict(source.get("source") or {})
        value = source_json.get("linkedWorkflowId")
        if isinstance(value, str) and value.strip():
            return value.strip()
        action = source.get("latestAction")
        if isinstance(action, dict):
            action_value = action.get("linkedWorkflowId")
            if isinstance(action_value, str) and action_value.strip():
                return action_value.strip()
        return None

    async def _append_batch_log(self, run: dict[str, Any], message: str) -> dict[str, Any]:
        logs = list(run.get("logs") or [])
        logs.append(f"{self._format_batch_log_time()} {message}")
        run["logs"] = logs[-500:]
        stored = await self._save_batch_run(run)
        await self._publish_batch_update(stored)
        return stored

    async def _publish_batch_update(
        self,
        run: dict[str, Any],
        *,
        event_type: str = "research.batch.updated",
    ) -> None:
        # This is the authoritative backend push for the idea currently being
        # processed, so the browser never needs to poll or be manually refreshed.
        source_payload: dict[str, Any] | None = None
        current_source_id = str(run.get("currentSourceId") or "").strip()
        if current_source_id:
            source = await self._repository.get_source(current_source_id)
            if source is not None:
                source_payload = (await self._source_summary(source)).model_dump(by_alias=True)
        enriched_run = await self._enrich_batch_run_source_titles(dict(run))
        run["evaluationResults"] = enriched_run.get("evaluationResults", [])
        run["errors"] = enriched_run.get("errors", [])
        published_run = _batch_run_summary_payload(enriched_run)
        await self._publish_research_event(
            event_type,
            {
                "runId": run.get("runId"),
                "run": published_run,
                "source": source_payload,
                "batchSnapshot": {
                    "status": run.get("status") or "idle",
                    "initial": dict(run.get("initial") or {}),
                    "totals": dict(run.get("totals") or {}),
                },
            },
        )

    async def _record_batch_error(self, run: dict[str, Any], source_id: str, stage: str, error: Any) -> dict[str, Any]:
        source = await self._repository.get_source(source_id) if source_id else None
        detail = self._batch_error_detail(
            error,
            stage=stage,
            operation=str(run.get("_batchCurrentOperation") or stage),
            source=source,
        )
        errors = list(run.get("errors") or [])
        errors.append(
            {
                "sourceId": source_id or None,
                "stage": stage,
                "operation": detail["operation"],
                "error": detail["message"],
                "errorType": detail["errorType"],
                "endpoint": detail.get("endpoint"),
                "httpStatus": detail.get("httpStatus"),
                "llmLogId": detail.get("llmLogId"),
                "model": detail.get("model"),
                "durationSeconds": detail.get("durationSeconds"),
                "timeoutSeconds": detail.get("timeoutSeconds"),
                "sourceType": detail.get("sourceType"),
                "sourceTitle": detail.get("sourceTitle"),
                "sourceUrl": detail.get("sourceUrl"),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        run["errors"] = errors[-200:]
        self._increment_batch_total(run, "failed")
        context_bits = [
            f"operation={detail['operation']}",
            f"stage={stage}",
            f"errorType={detail['errorType']}",
        ]
        if detail.get("httpStatus"):
            context_bits.append(f"httpStatus={detail['httpStatus']}")
        if detail.get("endpoint"):
            context_bits.append(f"endpoint={detail['endpoint']}")
        if detail.get("durationSeconds") is not None:
            context_bits.append(f"durationSeconds={detail['durationSeconds']}")
        if detail.get("timeoutSeconds") is not None:
            context_bits.append(f"timeoutSeconds={detail['timeoutSeconds']}")
        if detail.get("model"):
            context_bits.append(f"model={detail['model']}")
        if detail.get("llmLogId"):
            context_bits.append(f"llmLogId={detail['llmLogId']}")
        if detail.get("sourceType"):
            context_bits.append(f"sourceType={detail['sourceType']}")
        if detail.get("sourceTitle"):
            context_bits.append(f"title={detail['sourceTitle']}")
        if detail.get("sourceUrl"):
            context_bits.append(f"url={detail['sourceUrl']}")
        run = await self._append_batch_log(
            run,
            f"{source_id or 'batch'}: failed ({'; '.join(context_bits)}): {detail['message']}",
        )
        await self._push_task_notification(
            title="Idea batch item failed",
            message=f"{source_id or 'batch'} {detail['operation']} failed: {detail['message']}",
            source_id=source_id or str(run.get("runId") or ""),
            event_type="research.batch.item_failed",
            level="error",
            metadata={"status": "failed", "runId": run.get("runId"), "stage": stage, **detail},
            tenant_id=str(run.get("tenantId") or self._tenant_id),
            user_id=str(run.get("userId") or self._user_id or "guest"),
        )
        return run

    async def _save_batch_run(self, run: dict[str, Any]) -> dict[str, Any]:
        current_operation = run.get("_batchCurrentOperation")
        allow_status_resume = bool(run.get("_batchAllowStatusResume"))
        run_id = str(run.get("runId") or "").strip()
        if run_id:
            latest = await self._repository.get_batch_run(run_id)
            latest_status = str((latest or {}).get("status") or "")
            incoming_status = str(run.get("status") or "")
            if (
                latest_status in {"paused", "canceled"}
                and incoming_status in {"queued", "running"}
                and not (allow_status_resume and latest_status == "paused")
            ):
                merged = dict(run)
                merged["status"] = latest_status
                merged["llmPausedUntil"] = (latest or {}).get("llmPausedUntil")
                merged["logs"] = self._merge_batch_logs((latest or {}).get("logs"), run.get("logs"))
                if latest_status == "canceled":
                    merged["finishedAt"] = (latest or {}).get("finishedAt") or run.get("finishedAt")
                    merged["currentSourceId"] = None
                    merged["currentSourceTitle"] = None
                run = merged
        stored_payload = dict(run)
        stored_payload.pop("_batchCurrentOperation", None)
        stored_payload.pop("_batchAllowStatusResume", None)
        stored = await self._repository.save_batch_run(stored_payload)
        if current_operation:
            stored["_batchCurrentOperation"] = current_operation
        return stored

    @staticmethod
    def _merge_batch_logs(first: Any, second: Any) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for value in list(first or []) + list(second or []):
            text = str(value or "").strip()
            if text and text not in seen:
                merged.append(text)
                seen.add(text)
        return merged[-500:]

    @staticmethod
    def _batch_error_detail(
        error: Any,
        *,
        stage: str,
        operation: str,
        source: dict[str, Any] | None,
    ) -> dict[str, Any]:
        error_type = type(error).__name__ if isinstance(error, BaseException) else "Error"
        raw_message = str(error or "").strip() or error_type
        request = getattr(error, "request", None)
        response = getattr(error, "response", None)
        llm_log_id = str(getattr(error, "llm_log_id", "") or "").strip() or None
        model = str(getattr(error, "model", "") or "").strip() or None
        duration_ms_raw = getattr(error, "duration_ms", None)
        timeout_seconds_raw = getattr(error, "timeout_seconds", None)
        duration_seconds: float | None = None
        timeout_seconds: int | None = None
        try:
            duration_seconds = round(float(duration_ms_raw) / 1000.0, 1) if duration_ms_raw is not None else None
        except (TypeError, ValueError):
            duration_seconds = None
        try:
            timeout_seconds = int(timeout_seconds_raw) if timeout_seconds_raw is not None else None
        except (TypeError, ValueError):
            timeout_seconds = None
        endpoint = str(getattr(request, "url", "") or "").strip() or None
        http_status = getattr(response, "status_code", None)
        if endpoint is None:
            endpoint_match = re.search(r"url ['\"]([^'\"]+)['\"]", raw_message)
            if endpoint_match:
                endpoint = endpoint_match.group(1)
        if http_status is None:
            status_match = re.search(r"\b([45]\d{2})\b", raw_message)
            if status_match:
                http_status = int(status_match.group(1))
        response_text = str(getattr(response, "text", "") or "").strip()
        source_json = dict((source or {}).get("source") or {})
        source_type = str((source or {}).get("sourceType") or (source or {}).get("source_type") or "").strip() or None
        source_title = str((source or {}).get("title") or "").strip() or None
        source_url = str((source or {}).get("url") or source_json.get("contentUrl") or "").strip() or None

        if error_type in {"ReadTimeout", "TimeoutError"} or raw_message == "ReadTimeout":
            target = endpoint or "the configured provider endpoint"
            wait_text = f"waited {duration_seconds:g}s" if duration_seconds is not None else "waited until timeout"
            timeout_text = f"configured timeout {timeout_seconds}s" if timeout_seconds is not None else "the configured timeout"
            message = (
                f"{operation} timed out during batch stage {stage}; "
                f"{wait_text}; {target} did not return before {timeout_text}."
            )
        elif http_status is not None:
            message = f"{operation} failed during batch stage {stage}; HTTP {http_status}: {raw_message}"
        else:
            message = f"{operation} failed during batch stage {stage}: {raw_message}"
        if response_text:
            message = f"{message}; response={response_text[:500]}"
        return {
            "message": message,
            "errorType": error_type,
            "operation": operation,
            "endpoint": endpoint,
            "httpStatus": http_status,
            "llmLogId": llm_log_id,
            "model": model,
            "durationSeconds": duration_seconds,
            "timeoutSeconds": timeout_seconds,
            "sourceType": source_type,
            "sourceTitle": source_title,
            "sourceUrl": source_url,
        }

    @staticmethod
    def _increment_batch_total(run: dict[str, Any], key: str) -> None:
        totals = dict(run.get("totals") or {})
        totals[key] = int(totals.get(key) or 0) + 1
        run["totals"] = totals

    @staticmethod
    def _format_batch_log_time() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    @staticmethod
    def _parse_batch_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value.replace(tzinfo=value.tzinfo or UTC)
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=parsed.tzinfo or UTC)

    @staticmethod
    def _batch_rate_limit_pause(exc: Exception) -> _ResearchBatchRateLimitPause | None:
        text = str(exc or "")
        if "AI_PROVIDER_RATE_LIMITED" not in text and "429 Too Many Requests" not in text:
            return None
        retry_after = 900
        match = re.search(r"(?:retry_after|recommended_wait_seconds)\s*[:=]\s*['\"]?(\d+)", text)
        if match:
            retry_after = max(1, int(match.group(1)))
        retry_at = datetime.now(UTC) + timedelta(seconds=retry_after)
        return _ResearchBatchRateLimitPause(retry_after, retry_at, text)

    async def delete_source(self, source_id: str, *, owner_user_id: str | None = None) -> None:
        deleted = await self._repository.delete_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if not deleted:
            raise KeyError(source_id)

    async def _store_collected_candidate(
        self,
        source_type: str,
        candidate: dict[str, Any],
        dedup_enabled: bool,
        *,
        owner_user_id: str,
    ) -> tuple[str | None, str]:
        candidate_url = str(candidate.get("url") or "").strip()
        source_identity_key = self._source_identity_key(source_type, candidate_url)
        if source_identity_key:
            existing_by_identity = await self._repository.find_source_by_identity_key(
                source_type=source_type,
                source_identity_key=source_identity_key,
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=owner_user_id,
            )
            if existing_by_identity is not None:
                return str(existing_by_identity.get("sourceId") or ""), "duplicate"
        elif candidate_url:
            existing_by_url = await self._repository.find_source_by_url(
                candidate_url,
                tenant_id=self._tenant_id,
                user_id=self._user_id,
                owner_user_id=owner_user_id,
            )
            if existing_by_url is not None:
                return str(existing_by_url.get("sourceId") or ""), "duplicate"
        content_hash = hashlib.sha256(
            "\n".join(
                [
                    source_type,
                    candidate_url.lower(),
                    str(candidate.get("title") or "").strip().lower(),
                    str(candidate.get("summary") or "").strip().lower(),
                ]
            ).encode("utf-8")
        ).hexdigest()
        duplicate = await self._repository.find_source_by_hash(
            content_hash,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        source_id = f"src_{uuid4().hex[:16]}"
        if duplicate and dedup_enabled:
            source_payload_status = "duplicate"
            duplicate_of_source_id = duplicate.get("sourceId")
            status = "duplicate"
        else:
            source_payload_status = "collected"
            duplicate_of_source_id = None
            status = "created"
        if status == "created" and source_type == "youtube":
            candidate = self._enrich_youtube_candidate_with_subtitles(candidate)
        if status == "created" and source_type == "github":
            candidate = await asyncio.to_thread(self._enrich_github_candidate_with_readme, candidate)
        source_json = self._candidate_source_payload(source_type, candidate)
        await self._repository.create_source(
            {
                "source_id": source_id,
                "tenant_id": self._tenant_id,

                "owner_user_id": owner_user_id,
                "source_type": source_type,
                "title": str(candidate.get("title") or "Collected Strategy Idea")[:512],
                "url": candidate.get("url"),
                "source_identity_key": source_identity_key,
                "author": candidate.get("author"),
                "published_at": candidate.get("published_at"),
                "collected_at": datetime.now(UTC).replace(tzinfo=None),
                "raw_content_ref": candidate.get("url"),
                "raw_content_hash": content_hash,
                "symbols_mentioned": [],
                "timeframes_mentioned": [],
                "has_code": False,
                "public_code": source_type == "github",
                "rights_status": "public_summary",
                "processing_status": source_payload_status,
                "duplicate_of_source_id": duplicate_of_source_id,
                "source": source_json,
            }
        )
        return source_id, status

    @staticmethod
    def _candidate_source_payload(source_type: str, candidate: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "description": candidate.get("summary") or candidate.get("title") or "",
            "collected": True,
            "collectSourceType": source_type,
            "mediaUrls": candidate.get("media_urls") or [],
            "contentUrl": candidate.get("url"),
            "videoId": candidate.get("video_id"),
            "duration": candidate.get("duration"),
            "githubReadmeMarkdown": candidate.get("github_readme_markdown"),
            "githubReadmeFetchedAt": candidate.get("github_readme_fetched_at"),
            "githubReadmeUrl": candidate.get("github_readme_url"),
            "subtitleText": candidate.get("subtitle_text"),
            "subtitleLanguage": candidate.get("subtitle_language"),
            "subtitleFormat": candidate.get("subtitle_format"),
            "subtitleSource": candidate.get("subtitle_source"),
            "pinescript": candidate.get("pinescript"),
            "pinescriptSourceUrl": candidate.get("pinescript_source_url"),
            "pinescriptFetchedAt": candidate.get("pinescript_fetched_at"),
            "pinescriptCrawlMessage": candidate.get("pinescript_crawl_message"),
        }
        if candidate.get("subtitle_text"):
            payload["subtitleStatus"] = "completed"
            payload["subtitleError"] = None
            payload["subtitleGeneratedAt"] = datetime.now(UTC).isoformat()
        crawl_message = candidate.get("crawl_message")
        if crawl_message:
            payload["crawlMessage"] = crawl_message
        text_source = candidate.get("text_source")
        if text_source:
            payload["textSource"] = text_source
        return payload

    async def apply_action(
        self,
        source_id: str,
        payload: StudioResearchActionRequest,
        *,
        user_id: str = "guest",
        owner_user_id: str | None = None,
    ) -> tuple[dict[str, Any], StudioResearchSourceSummary]:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        if payload.action_type == "manual_input":
            source = await self._apply_manual_input(source, payload)
        metadata = dict(payload.metadata)
        if payload.duplicate_of_source_id:
            metadata["duplicateOfSourceId"] = payload.duplicate_of_source_id
        action = await self._repository.create_action(
            action_id=f"act_{uuid4().hex[:16]}",
            source_id=source_id,
            user_id=user_id,
            action_type=payload.action_type,
            note=payload.note,
            linked_workflow_id=payload.linked_workflow_id,
            linked_strategy_id=payload.linked_strategy_id,
            metadata=metadata,
        )
        if payload.action_type == "link_strategy" and payload.linked_workflow_id:
            refreshed = await self._repository.get_source(source_id)
            if refreshed is not None:
                source_json = dict(refreshed.get("source") or {})
                source_json.update(
                    {
                        "linkedWorkflowId": payload.linked_workflow_id,
                        "linkedWorkflowUpdatedAt": datetime.now(UTC).isoformat(),
                    }
                )
                await self._repository.update_source_payload(source_id, source=source_json)
        updated_source = await self.get_source(source_id, owner_user_id=owner_user_id)
        await self._publish_research_event(
            "research.source.action_applied",
            {
                "sourceId": source_id,
                "action": action,
                "source": updated_source.model_dump(by_alias=True),
            },
        )
        return action, updated_source

    async def update_source_notes(
        self,
        source_id: str,
        notes: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        source_json = dict(source.get("source") or {})
        source_json["notes"] = notes
        source_json["notesUpdatedAt"] = datetime.now(UTC).isoformat()
        await self._repository.update_source_payload(source_id, source=source_json)
        updated_source = await self.get_source(source_id, owner_user_id=owner_user_id)
        await self._publish_research_event(
            "research.source.notes_updated",
            {
                "sourceId": source_id,
                "source": updated_source.model_dump(by_alias=True),
            },
        )
        return updated_source

    async def _apply_manual_input(
        self,
        source: dict[str, Any],
        payload: StudioResearchActionRequest,
    ) -> dict[str, Any]:
        source_id = str(source["sourceId"])
        manual_text = str(payload.metadata.get("manualInputText") or payload.note or "").strip()
        pinescript = str(payload.metadata.get("pinescript") or payload.metadata.get("manualPinescript") or "").strip()
        manual_workflow = self._manual_workflow_payload(
            payload.metadata.get("manualWorkflow") or payload.metadata.get("manualEvaluation")
        )
        manual_evaluation = self._normalize_manual_evaluation(payload.metadata.get("manualEvaluation"))
        source_json = dict(source.get("source") or {})
        provided_media = payload.metadata.get("manualInputMediaUrls")
        media_candidates = provided_media if isinstance(provided_media, list) else []
        if not manual_text and not media_candidates and manual_evaluation is None and not pinescript:
            raise ValueError("Manual input text, media, AI evaluation, or Pinescript is required")
        updated = source
        if manual_text:
            updated = await self._save_manual_input_text(source, manual_text, media_candidates)
        elif media_candidates:
            media_urls = self._merge_media_urls(source_json.get("mediaUrls"), media_candidates)
            source_json.update(
                {
                    "manualInputSavedAt": datetime.now(UTC).isoformat(),
                    "mediaUrls": media_urls,
                }
            )
            updated = await self._repository.update_source_payload(source_id, source=source_json) or source
        if pinescript:
            refreshed_source = updated or source
            source_json = dict(refreshed_source.get("source") or {})
            source_json.update(
                {
                    "pinescript": pinescript,
                    "pinescriptSavedAt": datetime.now(UTC).isoformat(),
                }
            )
            updated = await self._repository.update_source_payload(source_id, source=source_json) or refreshed_source
        if manual_workflow is not None:
            updated = await self._save_manual_workflow(updated or source, manual_workflow)
            manual_evaluation = self._manual_workflow_evaluation(manual_workflow)
        if manual_evaluation is not None:
            await self._repository.save_evaluation(
                evaluation_id=f"eval_{uuid4().hex[:16]}",
                source_id=source_id,
                evaluation=manual_evaluation,
                llm_log_id=None,
            )
            refreshed = await self._repository.get_source(source_id)
            if refreshed is not None:
                updated = refreshed
        return updated

    @staticmethod
    def _manual_workflow_payload(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        workflow = value.get("workflow") if isinstance(value.get("workflow"), dict) else value
        if not isinstance(workflow, dict) or "workflowId" not in workflow or "nodes" not in workflow:
            return None
        return dict(workflow)

    @staticmethod
    def _manual_workflow_evaluation(workflow: dict[str, Any]) -> dict[str, Any]:
        profile = workflow.get("executionProfile") if isinstance(workflow.get("executionProfile"), dict) else {}
        symbol = str(profile.get("symbol") or "").strip()
        timeframe = str(profile.get("timeframe") or "").strip()
        name = str(workflow.get("name") or workflow.get("workflowId") or "Imported workflow").strip()
        node_types = [
            str(node.get("type") or "").strip()
            for node in workflow.get("nodes", [])
            if isinstance(node, dict) and str(node.get("type") or "").strip()
        ]
        scope = " ".join(item for item in (symbol, timeframe) if item)
        return {
            "recommendedAction": str(workflow.get("recommendedAction") or "review").strip() or "review",
            "strategySummary": f"Imported workflow: {name}{f' ({scope})' if scope else ''}.",
            "reasoningSummary": "Workflow JSON was manually imported and validated against the Strategy Studio graph contract.",
            "keyLogic": node_types,
            "missingInformation": [],
            "riskWarnings": [],
            "manualInputEvaluation": True,
            "workflowId": str(workflow.get("workflowId") or "").strip(),
        }

    async def _save_manual_workflow(
        self,
        source: dict[str, Any],
        workflow_payload: dict[str, Any],
    ) -> dict[str, Any]:
        service = self._studio_service
        if service is None:
            raise RuntimeError("Strategy Studio service is not configured")
        source_id = str(source["sourceId"])
        workflow_id = str(workflow_payload.get("workflowId") or "").strip()
        if not workflow_id:
            raise ValueError("Manual workflow requires workflowId")
        summary = await self._source_summary(source)
        baseline = self._build_workflow_payload(
            summary,
            self._manual_workflow_evaluation(workflow_payload),
            name=str(workflow_payload.get("name") or summary.title or "Research Workflow"),
            workflow_id=workflow_id,
        )
        normalized_payload = self._normalize_generated_workflow_payload(
            workflow_payload,
            baseline_payload=baseline,
            source_id=source_id,
            evaluation_id=None,
            generated_workflow_id=workflow_id,
            name=str(workflow_payload.get("name") or summary.title or "Research Workflow"),
        )
        workflow = StrategyStudioWorkflowDefinition.model_validate(normalized_payload)
        consistency_errors = self._workflow_symbol_timeframe_consistency_errors(workflow)
        if consistency_errors:
            raise ValueError("workflow symbol/timeframe consistency failed: " + "; ".join(consistency_errors))
        vector_errors = self._workflow_vectorization_errors(workflow)
        if vector_errors:
            raise ValueError("workflow vectorization check failed: " + "; ".join(vector_errors))
        issues = service._workflow_engine.validate(workflow)  # noqa: SLF001 - canonical validator belongs to Studio service.
        blocking = [item for item in issues if item.severity == "error"]
        if blocking:
            raise ValueError("workflow validation failed: " + "; ".join(item.message for item in blocking))
        saved = await service.save_workflow(
            workflow,
            change_note=f"Manually imported from research source {source_id}",
        )
        source_json = dict(source.get("source") or {})
        source_json.update(
            {
                "linkedWorkflowId": saved.workflow.workflow_id,
                "linkedWorkflowUpdatedAt": datetime.now(UTC).isoformat(),
                "manualWorkflowImportedAt": datetime.now(UTC).isoformat(),
            }
        )
        return await self._repository.update_source_payload(source_id, source=source_json) or source

    async def _save_manual_input_text(
        self,
        source: dict[str, Any],
        manual_text: str,
        media_candidates: list[Any],
    ) -> dict[str, Any]:
        source_id = str(source["sourceId"])
        source_json = dict(source.get("source") or {})
        previous_description = str(source_json.get("description") or "")
        media_urls = self._merge_media_urls(
            source_json.get("mediaUrls"),
            self._extract_manual_input_media_urls(manual_text, media_candidates),
        )
        source_json.pop("manualInputText", None)
        source_json.update(
            {
                "description": manual_text,
                "contentFormat": "markdown",
                "markdown": True,
                "manualInputSavedAt": datetime.now(UTC).isoformat(),
                "manualInputPreviousDescription": previous_description,
                "mediaUrls": media_urls,
            }
        )
        raw_content_hash = hashlib.sha256(
            "\n".join(["manual_input", source_id, manual_text]).encode("utf-8")
        ).hexdigest()
        updated = await self._repository.update_source_payload(
            source_id,
            raw_content_hash=raw_content_hash,
            source=source_json,
        )
        return updated or source

    async def enqueue_source_evaluation(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        await self._repository.update_source_status(source_id, "evaluation_pending")
        refreshed = await self._repository.get_source(source_id) or source
        summary = await self._source_summary(refreshed)
        await self._publish_research_event(
            "research.evaluation.queued",
            {"sourceId": source_id, "status": "queued", "source": summary.model_dump(by_alias=True)},
        )
        self._schedule_source_evaluation(source_id, tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
        return summary

    def _schedule_source_evaluation(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._evaluate_source_task(source_id, tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
        )
        self._evaluation_tasks.add(task)
        task.add_done_callback(self._evaluation_tasks.discard)

    async def _evaluate_source_task(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._repository.update_source_status(source_id, "evaluation_running")
            source = await self._repository.get_source(source_id)
            if source is not None:
                summary = await self._source_summary(source)
                await self._publish_research_event(
                    "research.evaluation.started",
                    {"sourceId": source_id, "status": "running", "source": summary.model_dump(by_alias=True)},
                )
            evaluation = await self.evaluate_source(
                source_id,
                tenant_id=tenant_id,
                user_id=user_id,
                credit_context=credit_context,
            )
            refreshed = await self._repository.get_source(source_id)
            payload: dict[str, Any] = {
                "sourceId": source_id,
                "status": "completed",
                "evaluation": evaluation,
            }
            if refreshed is not None:
                summary = await self._source_summary(refreshed)
                payload["source"] = summary.model_dump(by_alias=True)
            await self._publish_research_event("research.evaluation.completed", payload)
            credit_usage = evaluation.get("llmCreditUsage")
            usage_suffix = ""
            if isinstance(credit_usage, dict) and credit_usage.get("credits"):
                usage_suffix = f"; LLM used {credit_usage.get('credits')} credits"
            await self._push_task_notification(
                title="Research evaluation completed",
                message=(
                    f"Evaluation completed for {source_id}: "
                    f"{evaluation.get('recommendedAction') or 'review'}{usage_suffix}"
                ),
                source_id=source_id,
                event_type="research.evaluation.completed",
                level="info",
                metadata={
                    "status": "completed",
                    "evaluationId": evaluation.get("evaluationId"),
                    "recommendedAction": evaluation.get("recommendedAction"),
                    "overallScore": evaluation.get("overallScore"),
                    "llmLogId": evaluation.get("llmLogId"),
                    **({"llmCreditUsage": credit_usage} if isinstance(credit_usage, dict) else {}),
                },
                tenant_id=tenant_id,
                user_id=user_id,
            )
            await self._continue_after_evaluation(source_id, evaluation, tenant_id=tenant_id, user_id=user_id)
        except KeyError:
            await self._publish_research_event(
                "research.evaluation.failed",
                {"sourceId": source_id, "status": "failed", "error": "Source not found"},
            )
            await self._report_credit_terminal_failure(
                worker_context=credit_context,
                status="failed",
                product="studio_research_evaluation",
                run_id=f"{source_id}:evaluate",
                error="Source not found",
            )
        except Exception as exc:
            failure_status = getattr(exc, "status", "llm_request_failed")
            try:
                await self._repository.update_source_status(source_id, failure_status)
                refreshed = await self._repository.get_source(source_id)
            except Exception:
                refreshed = None
            payload = {"sourceId": source_id, "status": failure_status, "error": str(exc)}
            llm_log_id = getattr(exc, "llm_log_id", None)
            credit_usage = getattr(exc, "credit_usage", None)
            if llm_log_id:
                payload["llmLogId"] = llm_log_id
            if isinstance(credit_usage, dict):
                payload["llmCreditUsage"] = credit_usage
            if refreshed is not None:
                summary = await self._source_summary(refreshed)
                payload["source"] = summary.model_dump(by_alias=True)
            await self._publish_research_event("research.evaluation.failed", payload)
            await self._push_task_notification(
                title="Research evaluation failed",
                message=f"Evaluation failed for {source_id}: {str(exc) or failure_status}",
                source_id=source_id,
                event_type="research.evaluation.failed",
                level="error",
                metadata={
                    "status": failure_status,
                    "error": str(exc),
                    **({"llmLogId": llm_log_id} if llm_log_id else {}),
                    **({"llmCreditUsage": credit_usage} if isinstance(credit_usage, dict) else {}),
                },
                tenant_id=tenant_id,
                user_id=user_id,
            )
            await self._report_credit_terminal_failure(
                worker_context=credit_context,
                status="failed",
                product="studio_research_evaluation",
                run_id=f"{source_id}:evaluate",
                error=str(exc) or str(failure_status),
            )

    async def _continue_after_evaluation(
        self,
        source_id: str,
        evaluation: dict[str, Any],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        if not self._evaluation_requires_workflow(evaluation):
            await self.apply_action(
                source_id,
                StudioResearchActionRequest(
                    actionType="reject",
                    note="Automatically rejected after research evaluation; no workflow generation required.",
                    metadata={
                        "source": "research_evaluation_pipeline",
                        "evaluationId": evaluation.get("evaluationId"),
                        "recommendedAction": evaluation.get("recommendedAction"),
                        "overallScore": evaluation.get("overallScore"),
                    },
                ),
                user_id=user_id or self._user_id,
            )
            await self._repository.update_source_status(source_id, "reject")
            refreshed = await self._repository.get_source(source_id)
            if refreshed is not None:
                summary = await self._source_summary(refreshed)
                await self._publish_research_event(
                    "research.workflow.rejected",
                    {
                        "sourceId": source_id,
                        "status": "reject",
                        "source": summary.model_dump(by_alias=True),
                        "evaluation": evaluation,
                    },
                )
            return
        await self.enqueue_workflow_generation(
            source_id,
            StudioResearchGenerateWorkflowRequest(),
            tenant_id=tenant_id,
            user_id=user_id,
        )

    async def enqueue_workflow_generation(
        self,
        source_id: str,
        payload: StudioResearchGenerateWorkflowRequest,
        *,
        tenant_id: str | None = None,
        user_id: str = "guest",
        owner_user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        summary = await self._source_summary(source)
        evaluation = summary.latest_evaluation or {}
        if evaluation and not self._evaluation_requires_workflow(evaluation):
            raise ValueError("Research evaluation does not recommend workflow generation")
        await self._repository.update_source_status(source_id, "workflow_generation_pending")
        refreshed = await self._repository.get_source(source_id) or source
        summary = await self._source_summary(refreshed)
        await self._publish_research_event(
            "research.workflow.queued",
            {"sourceId": source_id, "status": "queued", "source": summary.model_dump(by_alias=True)},
        )
        self._schedule_workflow_generation(source_id, payload, tenant_id=tenant_id, user_id=user_id, credit_context=credit_context)
        return summary

    def _schedule_workflow_generation(
        self,
        source_id: str,
        payload: StudioResearchGenerateWorkflowRequest,
        *,
        tenant_id: str | None = None,
        user_id: str | None = "guest",
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        existing = self._workflow_generation_tasks.get(source_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._generate_workflow_task(
                source_id,
                payload,
                tenant_id=tenant_id,
                user_id=user_id,
                credit_context=credit_context,
            )
        )
        self._workflow_generation_tasks[source_id] = task
        task.add_done_callback(lambda _task: self._workflow_generation_tasks.pop(source_id, None))

    async def _generate_workflow_task(
        self,
        source_id: str,
        payload: StudioResearchGenerateWorkflowRequest,
        *,
        tenant_id: str | None = None,
        user_id: str | None = "guest",
        credit_context: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._repository.update_source_status(source_id, "workflow_generation_running")
            refreshed = await self._repository.get_source(source_id)
            if refreshed is not None:
                summary = await self._source_summary(refreshed)
                await self._publish_research_event(
                    "research.workflow.started",
                    {"sourceId": source_id, "status": "running", "source": summary.model_dump(by_alias=True)},
                )
            target_user_id = user_id or self._user_id
            result = await self.generate_workflow(
                source_id,
                payload,
                user_id=target_user_id,
                tenant_id=tenant_id,
                credit_context=credit_context,
            )
            await self._repository.update_source_status(source_id, "workflow_generated")
            refreshed = await self._repository.get_source(source_id)
            source_summary = await self._source_summary(refreshed) if refreshed is not None else result.source
            await self._publish_research_event(
                "research.workflow.completed",
                {
                    "sourceId": source_id,
                    "status": "completed",
                    "workflowId": result.workflow.workflow_id,
                    "source": source_summary.model_dump(by_alias=True),
                },
            )
            await self._push_task_notification(
                title="Workflow generation completed",
                message=f"Workflow generation completed for {source_id}: {result.workflow.workflow_id}",
                source_id=source_id,
                event_type="research.workflow.completed",
                level="info",
                metadata={
                    "status": "completed",
                    "workflowId": result.workflow.workflow_id,
                    "workflowName": result.workflow.name,
                },
                tenant_id=tenant_id,
                user_id=target_user_id,
            )
        except Exception as exc:
            LOGGER.exception("Research workflow generation failed for %s", source_id)
            await self._repository.update_source_status(source_id, "workflow_generation_failed")
            refreshed = await self._repository.get_source(source_id)
            payload: dict[str, Any] = {"sourceId": source_id, "status": "failed", "error": str(exc)}
            if refreshed is not None:
                summary = await self._source_summary(refreshed)
                payload["source"] = summary.model_dump(by_alias=True)
            await self._publish_research_event("research.workflow.failed", payload)
            await self._push_task_notification(
                title="Workflow generation failed",
                message=f"Workflow generation failed for {source_id}: {str(exc) or 'unknown error'}",
                source_id=source_id,
                event_type="research.workflow.failed",
                level="error",
                metadata={
                    "status": "workflow_generation_failed",
                    "error": str(exc),
                },
                tenant_id=tenant_id,
                user_id=target_user_id,
            )
            await self._report_credit_terminal_failure(
                worker_context=credit_context,
                status="failed",
                product="studio_research_workflow",
                run_id=f"{source_id}:generate-workflow",
                error=str(exc),
            )

    @staticmethod
    def _evaluation_requires_workflow(evaluation: dict[str, Any]) -> bool:
        action = str(evaluation.get("recommendedAction") or "").strip().lower()
        if action in {"generate_workflow", "generate-workflow", "create_workflow", "create-workflow"}:
            return True
        if action in {"review", "high_priority_review", "high-priority-review", "accept", "approved"}:
            return True
        return False

    async def evaluate_source(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = await self._repository.get_source(source_id)
        if source is None:
            raise KeyError(source_id)
        settings, _ = await self.get_settings()
        if not settings.llm.enabled:
            await self._repository.update_source_status(source_id, "llm_disabled")
            raise ResearchEvaluationError("Research LLM evaluation is disabled", status="llm_disabled")
        if self._llm_service is None:
            await self._repository.update_source_status(source_id, "llm_not_configured")
            raise ResearchEvaluationError("LLM service is not configured", status="llm_not_configured")
        result = await self._llm_service.run(
            module="strategy_research_evaluation",
            template_id=settings.llm.evaluation_template_id,
            variables={
                **self._evaluation_prompt_variables(source),
                "thresholds": settings.thresholds.model_dump(by_alias=True),
            },
            request_id=source_id,
            max_attempts=1,
            timeout_seconds=300,
        )
        credit_usage = await self._report_llm_token_usage(
            tenant_id=tenant_id,
            user_id=user_id,
            product="studio_research_evaluation",
            module="strategy_research_evaluation",
            request_id=source_id,
            result=result,
            credit_context=credit_context,
        )
        if not result.ok:
            await self._repository.update_source_status(source_id, "llm_request_failed")
            LOGGER.error(
                "Research evaluation LLM request failed",
                extra={
                    "event": "strategy_studio.research.evaluate.llm_request_failed",
                    "source_id": source_id,
                    "llm_log_id": result.log_id,
                    "error": result.error,
                },
            )
            raise ResearchEvaluationError(
                result.error or "LLM request failed",
                status="llm_request_failed",
                llm_log_id=getattr(result, "log_id", None),
                duration_ms=getattr(result, "duration_ms", None),
                timeout_seconds=300,
                model=getattr(result, "model", None),
                credit_usage=credit_usage,
            )
        if not isinstance(result.json_payload, dict):
            await self._repository.update_source_status(source_id, "llm_parse_failed")
            payload_type = "array" if isinstance(result.json_payload, list) else type(result.json_payload).__name__
            LOGGER.error(
                "Research evaluation LLM response is not a JSON object",
                extra={
                    "event": "strategy_studio.research.evaluate.llm_parse_failed",
                    "source_id": source_id,
                    "llm_log_id": result.log_id,
                    "payload_type": payload_type,
                    "response_preview": str(result.text or "")[:800],
                },
            )
            raise ResearchEvaluationError(
                f"LLM response did not contain a JSON object; parsed {payload_type}",
                status="llm_parse_failed",
                llm_log_id=getattr(result, "log_id", None),
                duration_ms=getattr(result, "duration_ms", None),
                timeout_seconds=300,
                model=getattr(result, "model", None),
                credit_usage=credit_usage,
            )
        evaluation = dict(result.json_payload)
        evaluation.setdefault("sourceId", source_id)
        evaluation.setdefault("recommendedAction", self._recommend_action(evaluation, settings))
        saved_evaluation = await self._repository.save_evaluation(
            evaluation_id=f"eval_{uuid4().hex[:16]}",
            source_id=source_id,
            evaluation=evaluation,
            llm_log_id=result.log_id,
        )
        if credit_usage is not None:
            saved_evaluation["llmCreditUsage"] = credit_usage
        return saved_evaluation

    def _evaluation_prompt_variables(self, source: dict[str, Any]) -> dict[str, Any]:
        idea = self._evaluation_idea_payload(source)
        target = self._evaluation_target_summary(idea)
        source_json = dict(source.get("source") or {})
        pinescript = str(source_json.get("pinescript") or "").strip()
        subtitle_text = str(source_json.get("subtitleText") or "").strip()
        files = [
            {
                "name": "idea.json",
                "mime_type": "application/json",
                "content": json.dumps(idea, ensure_ascii=False, indent=2),
            }
        ]
        attachment_names = ["idea.json"]
        if pinescript:
            files.append(
                {
                    "name": "pinescript.pine",
                    "mime_type": "text/plain",
                    "content": pinescript,
                }
            )
            attachment_names.append("pinescript.pine")
        if subtitle_text:
            files.append(
                {
                    "name": "subtitle.txt",
                    "mime_type": "text/plain",
                    "content": subtitle_text,
                }
            )
            attachment_names.append("subtitle.txt")
        return {
            "ideaDescription": target,
            "attachment_context_hint": (
                f"{attachment_names[0]} contains the selected idea context for this evaluation."
                if len(attachment_names) == 1
                else f"{', '.join(attachment_names)} contain the selected idea context for this evaluation."
            ),
            "files": files,
        }

    @staticmethod
    def _evaluation_target_summary(idea: dict[str, Any]) -> str:
        parts: list[str] = []
        title = str(idea.get("title") or "").strip()
        source_type = str(idea.get("sourceType") or "").strip()
        url = str(idea.get("url") or "").strip()
        if title:
            parts.append(f"title={title}")
        if source_type:
            parts.append(f"sourceType={source_type}")
        if url:
            parts.append(f"url={url}")
        return "Evaluate the research idea in idea.json" + (f" ({'; '.join(parts)})." if parts else ".")

    def _evaluation_idea_payload(self, source: dict[str, Any]) -> dict[str, Any]:
        source_json = dict(source.get("source") or {})
        description = str(source_json.get("description") or source_json.get("manualInputText") or "").strip()
        if self._is_url_only_tradingview_source(source):
            description = self._url_only_tradingview_evaluation_prompt(source)
        media_urls = source_json.get("mediaUrls")
        idea = {
            "sourceId": source.get("sourceId"),
            "sourceType": source.get("sourceType"),
            "title": source.get("title"),
            "url": source.get("url") or source_json.get("contentUrl"),
            "author": source.get("author"),
            "description": description,
            "symbolsMentioned": source.get("symbolsMentioned") or [],
            "timeframesMentioned": source.get("timeframesMentioned") or [],
            "rightsStatus": source.get("rightsStatus"),
            "mediaUrls": media_urls if isinstance(media_urls, list) else [],
            "githubReadmeMarkdown": source_json.get("githubReadmeMarkdown"),
        }
        return {key: value for key, value in idea.items() if value not in (None, "", [])}

    def _evaluation_source_payload(self, source: dict[str, Any]) -> dict[str, Any]:
        if not self._is_url_only_tradingview_source(source):
            return self._evaluation_idea_payload(source)
        url = str(source.get("url") or (source.get("source") or {}).get("contentUrl") or "").strip()
        source_payload = dict(source)
        source_json = dict(source_payload.get("source") or {})
        evaluation_prompt = self._url_only_tradingview_evaluation_prompt(source)
        source_json["description"] = evaluation_prompt
        source_json["evaluationPrompt"] = evaluation_prompt
        source_json["urlOnlyTradingViewEvaluation"] = True
        source_payload["source"] = source_json
        return self._evaluation_idea_payload(source_payload)

    @staticmethod
    def _url_only_tradingview_evaluation_prompt(source: dict[str, Any]) -> str:
        url = str(source.get("url") or (source.get("source") or {}).get("contentUrl") or "").strip()
        return f"你分析一下这个指标是否有效并评估价值：{url}"

    @staticmethod
    def _is_url_only_tradingview_source(source: dict[str, Any]) -> bool:
        if str(source.get("sourceType") or "").strip().lower() != "tradingview":
            return False
        source_json = dict(source.get("source") or {})
        url = str(source.get("url") or source_json.get("contentUrl") or "").strip()
        if not url:
            return False
        title = str(source.get("title") or "").strip()
        description = str(source_json.get("manualInputText") or source_json.get("description") or "").strip()
        if not description:
            return True
        normalized_description = re.sub(r"\s+", " ", description).strip().lower()
        normalized_title = re.sub(r"\s+", " ", title).strip().lower()
        normalized_url = url.strip().lower()
        if normalized_description in {normalized_title, normalized_url}:
            return True
        return len(normalized_description) < 24 and normalized_description in normalized_title

    @staticmethod
    def _normalize_manual_evaluation(value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("Manual AI evaluation must be a JSON object")
        evaluation = dict(value)
        if not evaluation:
            raise ValueError("Manual AI evaluation cannot be empty")
        nested_workflow = evaluation.get("workflow")
        if (
            not str(evaluation.get("recommendedAction") or "").strip()
            and isinstance(nested_workflow, dict)
        ):
            evaluation = dict(nested_workflow)
        recommended_action = str(evaluation.get("recommendedAction") or "").strip()
        if not recommended_action:
            raise ValueError("Manual AI evaluation requires recommendedAction")
        evaluation["recommendedAction"] = recommended_action
        number_fields = {
            "overallScore",
            "researchValueScore",
            "clarityScore",
            "implementabilityScore",
            "riskScore",
            "overfittingRiskScore",
            "sourceReliabilityScore",
            "studioCompatibilityScore",
        }
        for field in number_fields:
            if field not in evaluation or evaluation[field] in (None, ""):
                continue
            try:
                evaluation[field] = float(evaluation[field])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Manual AI evaluation field {field} must be numeric") from exc
        list_fields = {"keyLogic", "missingInformation", "riskWarnings"}
        for field in list_fields:
            if field not in evaluation or evaluation[field] is None:
                continue
            if not isinstance(evaluation[field], list) or not all(
                isinstance(item, str) for item in evaluation[field]
            ):
                raise ValueError(f"Manual AI evaluation field {field} must be a string array")
        text_fields = {"strategySummary", "reasoningSummary"}
        for field in text_fields:
            if field in evaluation and evaluation[field] is not None and not isinstance(evaluation[field], str):
                raise ValueError(f"Manual AI evaluation field {field} must be a string")
        evaluation["manualInputEvaluation"] = True
        return evaluation

    @staticmethod
    def _extract_manual_input_media_urls(text: str, media_candidates: list[Any]) -> list[str]:
        urls: list[str] = []
        for value in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
            urls.append(value.strip())
        for value in re.findall(r"<(?:img|video|audio|source)[^>]+(?:src|poster)=[\"']([^\"']+)[\"']", text, flags=re.IGNORECASE):
            urls.append(value.strip())
        for value in re.findall(r"https?://[^\s\"'<>]+", text):
            parsed = urlparse(value)
            if re.search(r"\.(?:avif|gif|jpe?g|png|svg|webp|m4v|mov|mp4|ogg|ogv|webm|aac|flac|m4a|mp3|oga|wav)(?:$|[?#])", parsed.path, flags=re.IGNORECASE):
                urls.append(value)
        for value in re.findall(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", text):
            urls.append(value)
        for value in media_candidates:
            if isinstance(value, str):
                urls.append(value)
        return StudioResearchService._merge_media_urls([], urls)

    @staticmethod
    def _merge_media_urls(existing: Any, incoming: list[str]) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for collection in (existing if isinstance(existing, list) else [], incoming):
            if isinstance(collection, str):
                values = [collection]
            elif isinstance(collection, list):
                values = collection
            else:
                values = []
            for value in values:
                if not isinstance(value, str):
                    continue
                clean = html.unescape(value.strip())
                if not clean:
                    continue
                if not (
                    clean.startswith("http://")
                    or clean.startswith("https://")
                    or clean.startswith("data:image/")
                ):
                    continue
                if clean in seen:
                    continue
                seen.add(clean)
                merged.append(clean)
        return merged[:24]

    async def enqueue_subtitle_generation(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(
            source_id,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            owner_user_id=owner_user_id,
        )
        if source is None:
            raise KeyError(source_id)
        if source.get("sourceType") != "youtube":
            raise ValueError("Subtitles can only be generated for YouTube ideas")
        source_json = dict(source.get("source") or {})
        url = html.unescape(str(source.get("url") or source_json.get("contentUrl") or "").strip())
        if not url:
            raise ValueError("YouTube source URL is required")
        source_json.update(
            {
                "subtitleStatus": "queued",
                "subtitleError": None,
                "subtitleQueuedAt": datetime.now(UTC).isoformat(),
            }
        )
        run_id = f"subtitles_{uuid4().hex[:16]}"
        source_json["subtitleRunId"] = run_id
        updated = await self._repository.update_source_payload(source_id, source=source_json) or source
        subtitle_run = await self._repository.save_collect_run({
            "runId": run_id,
            "taskType": "subtitles",
            "tenantId": tenant_id or self._tenant_id,
            "userId": user_id or self._user_id or "guest",
            "status": "running",
            "startedAt": datetime.now(UTC).replace(tzinfo=None),
            "finishedAt": None,
            "sourcesRequested": ["subtitles"],
            "totalFound": 1,
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": [{
                "sourceType": "youtube", "url": url, "title": source.get("title"),
                "textSummary": None, "sourceId": source_id, "status": "queued", "error": None,
            }],
            "logs": [f"queued subtitle generation for {source_id}"],
        })
        summary = await self._source_summary(updated)
        await self._publish_research_event(
            "research.subtitles.queued",
            {"sourceId": source_id, "runId": run_id, "run": subtitle_run, "status": "queued", "source": summary.model_dump(by_alias=True)},
        )
        self._schedule_subtitle_generation(source_id, tenant_id=tenant_id, user_id=user_id)
        return summary

    def _schedule_subtitle_generation(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        task = asyncio.create_task(self._generate_subtitles_task(source_id, tenant_id=tenant_id, user_id=user_id))
        self._subtitle_tasks.add(task)
        task.add_done_callback(self._subtitle_tasks.discard)

    async def _generate_subtitles_task(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        try:
            source = await self._repository.get_source(source_id)
            if source is None:
                raise KeyError(source_id)
            source_json = dict(source.get("source") or {})
            run_id = str(source_json.get("subtitleRunId") or "").strip()
            source_json.update(
                {
                    "subtitleStatus": "running",
                    "subtitleStartedAt": datetime.now(UTC).isoformat(),
                    "subtitleError": None,
                }
            )
            updated = await self._repository.update_source_payload(source_id, source=source_json) or source
            summary = await self._source_summary(updated)
            await self._publish_research_event(
                "research.subtitles.started",
                {
                    "sourceId": source_id, "runId": run_id,
                    "run": await self._update_crawl_run_item(run_id, source_id, status="running", log=f"started subtitle generation for {source_id}") if run_id else None,
                    "status": "running", "source": summary.model_dump(by_alias=True),
                },
            )
            result = await self.generate_subtitles(source_id)
            source_summary = result["source"]
            subtitle_run = await self._update_crawl_run_item(run_id, source_id, status="completed", log=f"completed subtitle generation for {source_id}") if run_id else None
            await self._publish_research_event(
                "research.subtitles.completed",
                {
                    "sourceId": source_id, "runId": run_id, "run": subtitle_run,
                    "status": "completed",
                    "source": source_summary.model_dump(by_alias=True),
                    "subtitleLanguage": result.get("subtitleLanguage"),
                    "subtitleFormat": result.get("subtitleFormat"),
                    "subtitleSource": result.get("subtitleSource"),
                },
            )
            await self._push_task_notification(
                title="YouTube subtitles completed",
                message=f"Subtitle crawl completed for {source_id}: {result.get('subtitleLanguage') or 'unknown language'}",
                source_id=source_id,
                event_type="research.subtitles.completed",
                level="info",
                metadata={
                    "status": "completed",
                    "subtitleLanguage": result.get("subtitleLanguage"),
                    "subtitleFormat": result.get("subtitleFormat"),
                    "subtitleSource": result.get("subtitleSource"),
                },
                tenant_id=tenant_id,
                user_id=user_id,
            )
        except KeyError:
            await self._publish_research_event(
                "research.subtitles.failed",
                {"sourceId": source_id, "status": "failed", "error": "Source not found"},
            )
            await self._push_task_notification(
                title="YouTube subtitles failed",
                message=f"Subtitle crawl failed for {source_id}: Source not found",
                source_id=source_id,
                event_type="research.subtitles.failed",
                level="error",
                metadata={"status": "failed", "error": "Source not found"},
                tenant_id=tenant_id,
                user_id=user_id,
            )
        except Exception as exc:
            try:
                source = await self._repository.get_source(source_id)
                if source is not None:
                    source_json = dict(source.get("source") or {})
                    source_json.update(
                        {
                            "subtitleStatus": "failed",
                            "subtitleError": str(exc),
                            "subtitleFailedAt": datetime.now(UTC).isoformat(),
                        }
                    )
                    updated = await self._repository.update_source_payload(source_id, source=source_json) or source
                    summary = await self._source_summary(updated)
                else:
                    summary = None
            except Exception:
                summary = None
            payload: dict[str, Any] = {"sourceId": source_id, "status": "failed", "error": str(exc)}
            run_id = str(locals().get("run_id") or "").strip()
            if run_id:
                payload["runId"] = run_id
                payload["run"] = await self._update_crawl_run_item(run_id, source_id, status="failed", error=str(exc), log=f"subtitle generation failed for {source_id}: {exc}")
            if summary is not None:
                payload["source"] = summary.model_dump(by_alias=True)
            await self._publish_research_event("research.subtitles.failed", payload)
            await self._push_task_notification(
                title="YouTube subtitles failed",
                message=f"Subtitle crawl failed for {source_id}: {str(exc)}",
                source_id=source_id,
                event_type="research.subtitles.failed",
                level="error",
                metadata={"status": "failed", "error": str(exc)},
                tenant_id=tenant_id,
                user_id=user_id,
            )

    async def generate_subtitles(self, source_id: str) -> dict[str, Any]:
        source = await self._repository.get_source(source_id)
        if source is None:
            raise KeyError(source_id)
        if source.get("sourceType") != "youtube":
            raise ValueError("Subtitles can only be generated for YouTube ideas")
        source_json = dict(source.get("source") or {})
        url = html.unescape(str(source.get("url") or source_json.get("contentUrl") or "").strip())
        if not url:
            raise ValueError("YouTube source URL is required")
        command = self._resolve_youtube_caption_command()
        if command is None:
            raise RuntimeError("yt-dlp is not installed in the Strategy Studio service container")
        metadata = await self._download_youtube_metadata_async(command, url)
        metadata_candidate = self._youtube_metadata_candidate(metadata, url)
        subtitle = await self._download_youtube_subtitle_async(command, url)
        if not subtitle or not subtitle.get("text"):
            raise RuntimeError("No native YouTube subtitles were found for this video")
        title = str(metadata_candidate.get("title") or source.get("title") or "").strip()
        description = str(metadata_candidate.get("summary") or source_json.get("description") or "").strip()
        if description:
            source_json["description"] = description
        source_json.update(
            {
                "subtitleText": subtitle["text"],
                "subtitleLanguage": subtitle["language"],
                "subtitleFormat": subtitle["format"],
                "subtitleSource": command,
                "subtitleStatus": "completed",
                "subtitleError": None,
                "subtitleGeneratedAt": datetime.now(UTC).isoformat(),
            }
        )
        content_hash = hashlib.sha256(
            f"{title or source.get('title')}\n{source_json.get('description')}\n{subtitle['text']}".encode("utf-8")
        ).hexdigest()
        updated_source = await self._repository.update_source_payload(
            source_id,
            title=title[:512] if title else None,
            raw_content_hash=content_hash,
            source=source_json,
        )
        if updated_source is None:
            raise KeyError(source_id)
        return {
            "source": await self._source_summary(updated_source),
            "subtitleLanguage": subtitle["language"],
            "subtitleFormat": subtitle["format"],
            "subtitleSource": command,
        }

    async def generate_workflow(
        self,
        source_id: str,
        payload: StudioResearchGenerateWorkflowRequest,
        *,
        studio_service: Any | None = None,
        user_id: str = "guest",
        tenant_id: str | None = None,
        credit_context: Mapping[str, Any] | None = None,
    ) -> StudioResearchGenerateWorkflowResponse:
        service = studio_service or self._studio_service
        if service is None:
            raise RuntimeError("Strategy Studio service is not configured")
        source = await self._repository.get_source(source_id)
        if source is None:
            raise KeyError(source_id)
        settings, _ = await self.get_settings()
        if not settings.llm.enabled:
            raise RuntimeError("Research workflow generation LLM is disabled")
        if self._llm_service is None:
            raise RuntimeError("LLM service is not configured")
        summary = await self._source_summary(source)
        evaluation = summary.latest_evaluation or {}
        if evaluation and not self._evaluation_requires_workflow(evaluation):
            raise ValueError("Research evaluation does not recommend workflow generation")
        evaluation_id = str(evaluation.get("evaluationId") or "").strip() or None
        linked_workflow_id = self._linked_id(summary, "linkedWorkflowId")
        generated_workflow_id = (
            payload.workflow_id
            or linked_workflow_id
            or f"wf-research-{self._slug(payload.name or summary.title or 'strategy-idea')}-{source_id[-6:]}"
        )
        baseline_payload = self._build_workflow_payload(
            summary,
            evaluation,
            name=payload.name or summary.title,
            workflow_id=generated_workflow_id,
        )
        result = await self._llm_service.run(
            module="strategy_research_workflow",
            template_id=settings.llm.workflow_template_id,
            variables=self._workflow_generation_prompt_variables(
                summary,
                evaluation,
                baseline_payload=baseline_payload,
                workflow_id=generated_workflow_id,
                name=payload.name or summary.title,
            ),
            request_id=f"{source_id}:generate_workflow",
            max_attempts=1,
            timeout_seconds=300,
        )
        credit_usage = await self._report_llm_token_usage(
            tenant_id=tenant_id,
            user_id=user_id,
            product="studio_research_workflow",
            module="strategy_research_workflow",
            request_id=f"{source_id}:generate_workflow",
            result=result,
            credit_context=credit_context,
        )
        if not result.ok:
            raise RuntimeError(result.error or "Workflow generation LLM request failed")
        if not isinstance(result.json_payload, dict):
            raise ValueError("Workflow generation LLM response did not contain a JSON object")
        workflow_payload = self._extract_generated_workflow_payload(result.json_payload)
        workflow_payload = self._normalize_generated_workflow_payload(
            workflow_payload,
            baseline_payload=baseline_payload,
            source_id=source_id,
            evaluation_id=evaluation_id,
            generated_workflow_id=generated_workflow_id,
            name=payload.name or summary.title,
        )
        workflow_payload["workflowId"] = generated_workflow_id
        workflow_payload["name"] = (payload.name or summary.title or workflow_payload.get("name") or "Research Workflow").strip()
        workflow_payload["origin"] = {
            **dict(workflow_payload.get("origin") or {}),
            "sourceType": "agent_generated",
        }
        workflow_payload["metadata"] = {
            **dict(workflow_payload.get("metadata") or {}),
            "researchSourceId": source_id,
            "researchEvaluationId": evaluation_id,
            "researchWorkflowLlmLogId": result.log_id,
            "researchWorkflowLlmCreditUsage": credit_usage,
            "generatedFromResearch": True,
        }
        workflow = StrategyStudioWorkflowDefinition.model_validate(workflow_payload)
        consistency_errors = self._workflow_symbol_timeframe_consistency_errors(workflow)
        if consistency_errors:
            raise ValueError("workflow symbol/timeframe consistency failed: " + "; ".join(consistency_errors))
        vector_errors = self._workflow_vectorization_errors(workflow)
        if vector_errors:
            raise ValueError("workflow vectorization check failed: " + "; ".join(vector_errors))
        issues = service._workflow_engine.validate(workflow)  # noqa: SLF001 - service owns canonical validation.
        blocking = [item for item in issues if item.severity == "error"]
        if blocking:
            detail = "; ".join(item.message for item in blocking) or "workflow validation failed"
            raise ValueError(f"workflow validation failed: {detail}")
        created = linked_workflow_id is None
        saved = await service.save_workflow(
            workflow,
            change_note=f"Generated from research source {source_id}",
        )
        action, updated_source = await self.apply_action(
            source_id,
            StudioResearchActionRequest(
                actionType="link_strategy",
                linkedWorkflowId=saved.workflow.workflow_id,
                note="Generated workflow from research source.",
                metadata={
                    "generatedWorkflowId": saved.workflow.workflow_id,
                    "evaluationId": evaluation_id,
                    "sourceId": source_id,
                    "llmLogId": result.log_id,
                    "llmCreditUsage": credit_usage,
                },
            ),
            user_id=user_id,
        )
        _ = action
        return StudioResearchGenerateWorkflowResponse(
            workflow=saved.workflow,
            source=updated_source,
            created=created,
            issues=issues,
            updatedAt=saved.updated_at,
        )

    def _workflow_generation_prompt_variables(
        self,
        source: StudioResearchSourceSummary,
        evaluation: dict[str, Any],
        *,
        baseline_payload: dict[str, Any],
        workflow_id: str,
        name: str | None,
    ) -> dict[str, Any]:
        source_json = dict(source.source or {})
        files = [
            {
                "name": "idea.json",
                "mime_type": "application/json",
                "content": json.dumps(self._evaluation_idea_payload(source.model_dump(by_alias=True)), ensure_ascii=False, indent=2),
            },
            {
                "name": "evaluation.json",
                "mime_type": "application/json",
                "content": json.dumps(evaluation, ensure_ascii=False, indent=2),
            },
            {
                "name": "baseline_workflow_contract.json",
                "mime_type": "application/json",
                "content": json.dumps(
                    self._workflow_generation_baseline_contract(baseline_payload),
                    ensure_ascii=False,
                    indent=2,
                ),
            },
        ]
        pinescript = str(source_json.get("pinescript") or "").strip()
        subtitle_text = str(source_json.get("subtitleText") or "").strip()
        if pinescript:
            files.append({"name": "pinescript.pine", "mime_type": "text/plain", "content": self._llm_context_excerpt(pinescript)})
        if subtitle_text:
            files.append({"name": "subtitle.txt", "mime_type": "text/plain", "content": self._llm_context_excerpt(subtitle_text)})
        return {
            "workflowId": workflow_id,
            "workflowName": name or source.title,
            "ideaDescription": self._evaluation_target_summary(self._evaluation_idea_payload(source.model_dump(by_alias=True))),
            "requiredContract": (
                "Return one JSON object with key workflow. The workflow uses the current Strategy Studio workflow schema, is publishable, "
                "vectorized, and use source.market_bars -> indicator/feature nodes -> "
                "decision.signal_rule_engine -> execution.trade_signal_batch. "
                "Use workflow.metadata keys researchSourceId, researchEvaluationId, and generatedFromResearch for research lineage. "
                "Set outputNodeId to the execution.trade_signal_batch node and outputContract.type to trade_signal_batch. "
                "Keep executionProfile.symbol/timeframe, universeSpec.primaryTimeframe, dataSubscriptionSpec subscriptions, "
                "and market bar node config symbol/timeframe identical."
            ),
            "files": files,
        }

    @staticmethod
    def _workflow_generation_baseline_contract(baseline_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "workflowId": baseline_payload.get("workflowId"),
            "name": baseline_payload.get("name"),
            "executionProfile": baseline_payload.get("executionProfile"),
            "workflowConfig": baseline_payload.get("workflowConfig"),
            "universeSpec": baseline_payload.get("universeSpec"),
            "dataSubscriptionSpec": baseline_payload.get("dataSubscriptionSpec"),
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
            "requiredNodeTypes": [
                "source.market_bars",
                "decision.signal_rule_engine",
                "execution.trade_signal_batch",
            ],
            "defaultRuntimeSpecsAvailable": bool(baseline_payload.get("runtimeSpecs")),
            "defaultSimulationSpecAvailable": bool(baseline_payload.get("simulationSpec")),
        }

    @staticmethod
    def _llm_context_excerpt(value: str, *, limit: int = 12000) -> str:
        text = str(value or "").strip()
        if len(text) <= limit:
            return text
        head = text[: limit // 2].rstrip()
        tail = text[-(limit // 2) :].lstrip()
        return f"{head}\n\n/* ... omitted middle for LLM context length; source is stored in full in research source ... */\n\n{tail}"

    @staticmethod
    def _extract_generated_workflow_payload(payload: dict[str, Any]) -> dict[str, Any]:
        workflow = payload.get("workflow")
        if isinstance(workflow, dict):
            return dict(workflow)
        if "workflowId" in payload or "nodes" in payload:
            return dict(payload)
        raise ValueError("Workflow generation LLM response must include a workflow object")

    @staticmethod
    def _normalize_generated_workflow_payload(
        workflow_payload: dict[str, Any],
        *,
        baseline_payload: dict[str, Any],
        source_id: str,
        evaluation_id: str | None,
        generated_workflow_id: str,
        name: str | None,
    ) -> dict[str, Any]:
        normalized = dict(workflow_payload)
        normalized["workflowId"] = generated_workflow_id
        normalized.setdefault("name", name or baseline_payload.get("name") or "Research Workflow")
        normalized.setdefault("category", "research")
        normalized.setdefault("status", "draft")
        normalized.setdefault("executionProfile", baseline_payload["executionProfile"])
        normalized.setdefault("workflowConfig", baseline_payload["workflowConfig"])
        normalized.setdefault("universeSpec", baseline_payload["universeSpec"])
        normalized.setdefault("dataSubscriptionSpec", baseline_payload["dataSubscriptionSpec"])
        normalized.setdefault("runtimeSpecs", baseline_payload["runtimeSpecs"])
        normalized.setdefault("simulationSpec", baseline_payload["simulationSpec"])
        normalized.setdefault("metadata", {})
        normalized["nodes"] = [
            StudioResearchService._normalize_generated_workflow_node(item)
            for item in normalized.get("nodes", [])
            if isinstance(item, dict)
        ]
        normalized["edges"] = [
            StudioResearchService._normalize_generated_workflow_edge(item)
            for item in normalized.get("edges", [])
            if isinstance(item, dict)
        ]
        metadata = dict(normalized.get("metadata") or {})
        metadata.update(
            {
                "researchSourceId": source_id,
                "researchEvaluationId": evaluation_id,
                "generatedFromResearch": True,
            }
        )
        for key in ("sourceWorkspaceId", "sourceWorkspace", "source_workspace_id", "source_workspace"):
            metadata.pop(key, None)
        normalized["metadata"] = metadata
        normalized["outputContract"] = {"type": "trade_signal_batch", "publishable": True}
        return normalized

    @staticmethod
    def _normalize_generated_workflow_node(node: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(node)
        if "nodeId" not in normalized and isinstance(normalized.get("id"), str):
            normalized["nodeId"] = normalized["id"]
        if "title" not in normalized and isinstance(normalized.get("name"), str):
            normalized["title"] = normalized["name"]
        normalized.pop("id", None)
        normalized.pop("name", None)
        if "type" not in normalized and isinstance(normalized.get("nodeType"), str):
            normalized["type"] = normalized["nodeType"]
        normalized.pop("nodeType", None)
        normalized.setdefault("title", str(normalized.get("nodeId") or normalized.get("type") or "Node"))
        normalized.setdefault("config", {})
        return normalized

    @staticmethod
    def _normalize_generated_workflow_edge(edge: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(edge)
        if "fromNodeId" not in normalized and isinstance(normalized.get("source"), str):
            normalized["fromNodeId"] = normalized["source"]
        if "toNodeId" not in normalized and isinstance(normalized.get("target"), str):
            normalized["toNodeId"] = normalized["target"]
        if "toInputKey" not in normalized and isinstance(normalized.get("targetPort"), str):
            normalized["toInputKey"] = normalized["targetPort"]
        if "fromPath" not in normalized and isinstance(normalized.get("sourcePath"), str):
            normalized["fromPath"] = normalized["sourcePath"]
        if "fromNodeId" not in normalized and isinstance(normalized.get("sourceNodeId"), str):
            normalized["fromNodeId"] = normalized["sourceNodeId"]
        if "toNodeId" not in normalized and isinstance(normalized.get("targetNodeId"), str):
            normalized["toNodeId"] = normalized["targetNodeId"]
        normalized.pop("edgeId", None)
        normalized.pop("id", None)
        normalized.pop("source", None)
        normalized.pop("target", None)
        normalized.pop("sourcePort", None)
        normalized.pop("targetPort", None)
        normalized.pop("sourcePath", None)
        normalized.pop("targetPath", None)
        normalized.pop("sourceNodeId", None)
        normalized.pop("targetNodeId", None)
        if normalized.get("fromPath") == "bars":
            normalized["fromPath"] = "$.data.bars"
        elif normalized.get("fromPath") == "decision":
            normalized["fromPath"] = "$"
        return normalized

    @staticmethod
    def _workflow_symbol_timeframe_consistency_errors(workflow: StrategyStudioWorkflowDefinition) -> list[str]:
        errors: list[str] = []
        symbol = str(workflow.execution_profile.symbol or "").strip().upper()
        timeframe = str(workflow.execution_profile.timeframe or "").strip()
        primary_timeframe = str(workflow.universe_spec.primary_timeframe or "").strip()
        if primary_timeframe and timeframe and primary_timeframe != timeframe:
            errors.append(f"executionProfile.timeframe={timeframe} differs from universeSpec.primaryTimeframe={primary_timeframe}")
        universe_symbols = {str(item).strip().upper() for item in workflow.universe_spec.symbols if str(item).strip()}
        if symbol and universe_symbols and symbol not in universe_symbols:
            errors.append(f"executionProfile.symbol={symbol} is not in universeSpec.symbols")
        for subscription in workflow.data_subscription_spec.subscriptions:
            sub_symbol = str(subscription.symbol or "").strip().upper()
            sub_timeframe = str(subscription.timeframe or "").strip()
            if symbol and sub_symbol and sub_symbol != symbol:
                errors.append(f"subscription {subscription.subscription_id} symbol={sub_symbol} differs from {symbol}")
            if timeframe and sub_timeframe and sub_timeframe != timeframe:
                errors.append(f"subscription {subscription.subscription_id} timeframe={sub_timeframe} differs from {timeframe}")
        for node in workflow.nodes:
            if node.type not in {"source.market_bars", "input.market_bars"}:
                continue
            node_symbol = str(node.config.get("symbol") or "").strip().upper()
            node_timeframe = str(node.config.get("timeframe") or node.config.get("interval") or "").strip()
            if symbol and node_symbol and node_symbol != symbol:
                errors.append(f"node {node.node_id} symbol={node_symbol} differs from {symbol}")
            if timeframe and node_timeframe and node_timeframe != timeframe:
                errors.append(f"node {node.node_id} timeframe={node_timeframe} differs from {timeframe}")
        return errors

    @staticmethod
    def _workflow_vectorization_errors(workflow: StrategyStudioWorkflowDefinition) -> list[str]:
        node_types = {node.type for node in workflow.nodes if node.enabled}
        errors: list[str] = []
        if "decision.coded_signal" in node_types:
            errors.append("generated research workflows use decision.signal_rule_engine for vectorized signal computation")
        if not ({"source.market_bars", "input.market_bars"} & node_types):
            errors.append("workflow must include source.market_bars or input.market_bars")
        if "decision.signal_rule_engine" not in node_types:
            errors.append("workflow must include decision.signal_rule_engine for vectorized signal computation")
        if "execution.trade_signal_batch" not in node_types:
            errors.append("workflow must include execution.trade_signal_batch")
        output_node = next((node for node in workflow.nodes if node.node_id == workflow.output_node_id), None)
        if output_node is None or output_node.type != "execution.trade_signal_batch":
            errors.append("outputNodeId must point to execution.trade_signal_batch")
        for node in workflow.nodes:
            if not node.enabled or node.type != "decision.signal_rule_engine":
                continue
            try:
                compile_signal_rule_engine_config(
                    node.config,
                    available_features=available_signal_rule_features(workflow, node.node_id),
                    node_id=node.node_id,
                )
            except SignalRuleEngineDslError as exc:
                errors.append(
                    "decision.signal_rule_engine DSL invalid "
                    f"at node {node.node_id}, rule {exc.rule_id or '-'}, path {exc.path}: {exc}"
                )
        return errors

    @staticmethod
    def _linked_id(source: StudioResearchSourceSummary, key: str) -> str | None:
        latest = source.latest_action if isinstance(source.latest_action, dict) else {}
        value = latest.get(key)
        return str(value).strip() if isinstance(value, str) and value.strip() else None

    async def _source_summary(self, source: dict[str, Any]) -> StudioResearchSourceSummary:
        payload = dict(source)
        payload["latestEvaluation"] = await self._repository.latest_evaluation(str(source["sourceId"]))
        payload["latestAction"] = await self._repository.latest_action(str(source["sourceId"]))
        return StudioResearchSourceSummary.model_validate(payload)

    async def _maybe_enrich_github_readme(self, source: dict[str, Any]) -> dict[str, Any]:
        source_json = dict(source.get("source") or {})
        if str(source_json.get("githubReadmeMarkdown") or "").strip():
            return source
        url = str(source.get("url") or source_json.get("contentUrl") or "").strip()
        if not url:
            return source
        enriched = await asyncio.to_thread(self._enrich_github_candidate_with_readme, {"url": url})
        readme = str(enriched.get("github_readme_markdown") or "").strip()
        if not readme:
            return source
        source_json.update(
            {
                "githubReadmeMarkdown": readme,
                "githubReadmeFetchedAt": enriched.get("github_readme_fetched_at"),
                "githubReadmeUrl": enriched.get("github_readme_url"),
            }
        )
        updated = await self._repository.update_source_payload(str(source["sourceId"]), source=source_json)
        return updated or source

    def _hash_manual_source(self, payload: StudioResearchManualSourceRequest) -> str:
        normalized = "\n".join(
            [
                "manual",
                (payload.title or "").strip().lower(),
                payload.description.strip().lower(),
                (payload.source_url or "").strip().lower(),
            ]
        )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _fetch_collect_candidates(self, source_type: str, url: str, limit: int) -> list[dict[str, Any]]:
        if not self._looks_like_feed_url(url):
            rendered = self._fetch_rendered_collect_page(url)
            if rendered:
                return self._parse_html_candidates(source_type, url, rendered, limit)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "AlgoTraderStrategyStudio/1.0",
                "Accept": "application/rss+xml, application/atom+xml, text/html;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                content_type = str(response.headers.get("content-type") or "")
                raw = response.read(512_000)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"collector returned HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(str(exc.reason)) from exc
        text = raw.decode("utf-8", errors="replace")
        if "xml" in content_type or text.lstrip().startswith("<?xml") or "<rss" in text[:500].lower() or "<feed" in text[:500].lower():
            return self._parse_feed_candidates(source_type, url, text, limit)
        return self._parse_html_candidates(source_type, url, text, limit)

    def _fetch_direct_url_candidate(self, source_type: str, url: str) -> dict[str, Any]:
        url = self._normalize_candidate_url(source_type, url)
        if source_type == "github" and self._parse_github_repo_url(url) is not None:
            owner, repo = self._parse_github_repo_url(url) or ("", "")
            return {"url": url, "title": f"{owner}/{repo}", "summary": f"{owner}/{repo}"}
        try:
            return self._fetch_rendered_url_candidate(source_type, url)
        except Exception as exc:
            if not self._is_rendered_browser_session_closed_error(exc):
                raise
            self._emit_rendered_crawl_progress(
                f"browser session closed during rendered crawl; reopening browser and retrying {url}"
            )
            LOGGER.warning(
                "Rendered crawl browser session was closed; retrying once with a new browser session for %s",
                url,
            )
            return self._fetch_rendered_url_candidate(source_type, url)

    @staticmethod
    def _is_rendered_browser_session_closed_error(exc: Exception) -> bool:
        message = str(exc)
        return (
            "Manual browser intervention was interrupted because the crawler browser context was closed" in message
            or "Target page, context or browser has been closed" in message
            or "TargetClosedError" in message
        )

    def _emit_rendered_crawl_progress(self, message: str) -> None:
        callback = getattr(self._crawl_progress_local, "callback", None)
        if callback is None:
            return
        try:
            callback(message)
        except Exception:
            LOGGER.debug("Failed to emit rendered crawl progress: %s", message, exc_info=True)

    async def _fetch_youtube_subtitle_candidate(
        self,
        source: dict[str, Any],
        url: str,
        *,
        progress_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        command = self._resolve_youtube_caption_command()
        if command is None:
            raise RuntimeError("yt-dlp is not installed in the Strategy Studio service container")
        if progress_callback is not None:
            await progress_callback(f"resolved yt-dlp command: {command}")
            await progress_callback(f"fetching YouTube video metadata for {url}")
        metadata = await self._download_youtube_metadata_async(command, url, progress_callback=progress_callback)
        metadata_candidate = self._youtube_metadata_candidate(metadata, url)
        if progress_callback is not None:
            await progress_callback(
                "yt-dlp metadata completed: "
                f"title={metadata_candidate.get('title')!r}, descriptionChars={len(str(metadata_candidate.get('summary') or ''))}"
            )
            await progress_callback(f"starting yt-dlp subtitle download for {url}")
        subtitle = await self._download_youtube_subtitle_async(command, url, progress_callback=progress_callback)
        if not subtitle or not subtitle.get("text"):
            raise RuntimeError("No native YouTube subtitles were found for this video")
        if progress_callback is not None:
            await progress_callback(
                "yt-dlp subtitle download completed: "
                f"language={subtitle['language']}, format={subtitle['format']}, chars={len(subtitle['text'])}"
            )
        title = str(metadata_candidate.get("title") or source.get("title") or "").strip() or self._placeholder_title_from_url("youtube", url)
        summary = str(
            metadata_candidate.get("summary")
            or (source.get("source") or {}).get("description")
            or source.get("title")
            or url
        ).strip()
        return {
            "url": self._normalize_candidate_url("youtube", url),
            "title": title,
            "summary": summary,
            "published_at": metadata_candidate.get("published_at"),
            "author": metadata_candidate.get("author") or source.get("author"),
            "media_urls": metadata_candidate.get("media_urls") or [],
            "duration": metadata_candidate.get("duration"),
            "subtitle_text": subtitle["text"],
            "subtitle_language": subtitle["language"],
            "subtitle_format": subtitle["format"],
            "subtitle_source": command,
            **self._youtube_metadata_from_url(url),
        }

    @staticmethod
    def _placeholder_title_from_url(source_type: str, url: str) -> str:
        parsed = urlparse(url)
        if source_type == "github":
            repo = StudioResearchService._parse_github_repo_url(url)
            if repo is not None:
                owner, name = repo
                return f"{owner}/{name}"
        path = parsed.path.strip("/") or parsed.hostname or url
        title = path.split("/")[-1] or parsed.hostname or url
        return html.unescape(title.replace("-", " ").replace("_", " "))[:180] or url

    def _fetch_rendered_url_candidate(self, source_type: str, url: str) -> dict[str, Any]:
        if sync_playwright is None:
            raise RuntimeError("playwright is not installed in the Strategy Studio service container")
        cdp_url = os.environ.get("STRATEGY_STUDIO_CRAWLER_CDP_URL", "").strip()
        user_data_dir = os.environ.get("STRATEGY_STUDIO_CRAWLER_USER_DATA_DIR", "").strip()
        browser_channel = self._crawler_browser_channel()
        headless = self._env_bool("STRATEGY_STUDIO_CRAWLER_HEADLESS", default=True)
        manual_timeout_seconds = self._crawler_manual_intervention_timeout_seconds()
        with sync_playwright() as playwright:
            browser = None
            context = None
            page = None
            connected_over_cdp = False
            try:
                if cdp_url:
                    self._emit_rendered_crawl_progress(f"connecting to crawler browser over CDP for {url}")
                    browser = playwright.chromium.connect_over_cdp(cdp_url, timeout=15000)
                    context = browser.contexts[0] if browser.contexts else browser.new_context()
                    connected_over_cdp = True
                elif user_data_dir:
                    self._emit_rendered_crawl_progress(f"launching persistent crawler browser for {url}")
                    context = playwright.chromium.launch_persistent_context(
                        user_data_dir=user_data_dir,
                        headless=headless,
                        channel=browser_channel,
                        user_agent=self._browser_user_agent(),
                        locale="en-US",
                        timezone_id="America/New_York",
                        viewport={"width": 1440, "height": 1100},
                    )
                else:
                    self._emit_rendered_crawl_progress(f"launching crawler browser for {url}")
                    browser = playwright.chromium.launch(headless=headless, channel=browser_channel)
                    context = browser.new_context(
                        user_agent=self._browser_user_agent(),
                        locale="en-US",
                        timezone_id="America/New_York",
                        viewport={"width": 1440, "height": 1100},
                    )
                self._emit_rendered_crawl_progress(f"crawler browser ready for {url}")
                page = context.new_page()
                page.set_default_timeout(5000 if source_type == "tradingview" else 15000)
                try:
                    self._emit_rendered_crawl_progress(f"loading rendered page for {url}")
                    page.goto(url, wait_until="domcontentloaded", timeout=30000 if source_type == "tradingview" else 45000)
                    self._emit_rendered_crawl_progress(f"rendered page loaded for {url}")
                except PlaywrightTimeoutError:
                    if source_type != "tradingview":
                        raise
                    self._emit_rendered_crawl_progress(
                        f"TradingView page timed out before domcontentloaded; continuing with current browser state for {url}"
                    )
                    LOGGER.warning(
                        "TradingView detail page timed out before domcontentloaded; continuing with current browser state: %s",
                        url,
                    )
                self._wait_for_rendered_page_ready(page, source_type=source_type, requested_url=url)
                self._emit_rendered_crawl_progress(f"rendered page ready for {url}")
                page.wait_for_timeout(2500)
                self._prepare_rendered_page_for_snapshot(
                    page,
                    scroll_steps=0 if source_type == "tradingview" else 4,
                )
                title, body_text, final_url = self._rendered_page_snapshot(page, url)
                self._emit_rendered_crawl_progress(
                    f"captured rendered page snapshot for {url}: title={title!r}, textLength={len(body_text)}"
                )
                manual_reason = self._rendered_crawl_manual_intervention_reason(
                    source_type=source_type,
                    requested_url=url,
                    final_url=final_url,
                    title=title,
                    body_text=body_text,
                )
                if manual_reason is not None and self._should_auto_retry_manual_intervention_url(
                    source_type=source_type,
                    requested_url=url,
                    final_url=final_url,
                    title=title,
                    body_text=body_text,
                ):
                    recovered = self._reload_rendered_crawl_page_in_new_tab(
                        context,
                        source_type=source_type,
                        requested_url=url,
                        reason=manual_reason,
                    )
                    if recovered is not None:
                        page, title, body_text, final_url = recovered
                        manual_reason = self._rendered_crawl_manual_intervention_reason(
                            source_type=source_type,
                            requested_url=url,
                            final_url=final_url,
                            title=title,
                            body_text=body_text,
                        )
                if manual_reason is not None:
                    title, body_text, final_url = self._wait_for_manual_rendered_crawl_intervention(
                        page,
                        context=context,
                        source_type=source_type,
                        requested_url=url,
                        reason=manual_reason,
                        timeout_seconds=manual_timeout_seconds,
                    )
                self._validate_rendered_crawl_result(
                    source_type=source_type,
                    requested_url=url,
                    final_url=final_url,
                    title=title,
                    body_text=body_text,
                )
                html_text = "" if source_type == "tradingview" else page.content()
                summary = body_text or self._extract_html_description(html_text) or title
                media_urls = self._extract_feed_media_urls(ET.Element("empty"), html_text, url) if html_text else []
                if source_type == "tradingview":
                    description_length = len(str(summary or "").strip())
                    self._emit_rendered_crawl_progress(
                        f"fetched TradingView description for {url}: title={title!r}, textLength={description_length}"
                    )
                    LOGGER.info(
                        "Fetched TradingView description for %s: title=%r textLength=%s finalUrl=%s",
                        url,
                        title,
                        description_length,
                        final_url,
                    )
                candidate: dict[str, Any] = {
                    "url": url,
                    "title": title,
                    "summary": summary[:80_000],
                    "media_urls": media_urls,
                    "published_at": None,
                    "text_source": "rendered_browser_cdp" if connected_over_cdp else "rendered_browser",
                }
                if source_type == "youtube":
                    candidate.update(self._youtube_metadata_from_url(url))
                if source_type == "tradingview":
                    pinescript, pinescript_url = self._fetch_tradingview_pinescript_from_rendered_page(
                        page,
                        context=context,
                        requested_url=url,
                    )
                    if pinescript:
                        pinescript_lines = len([line for line in pinescript.splitlines() if line.strip()])
                        candidate.update(
                            {
                                "pinescript": pinescript,
                                "pinescript_source_url": pinescript_url or final_url,
                                "pinescript_fetched_at": datetime.now(UTC).isoformat(),
                            }
                        )
                        self._emit_rendered_crawl_progress(
                            f"fetched TradingView PineScript for {url}: lines={pinescript_lines}, chars={len(pinescript)}"
                        )
                        LOGGER.info(
                            "Fetched TradingView PineScript for %s: lines=%s chars=%s sourceUrl=%s",
                            url,
                            pinescript_lines,
                            len(pinescript),
                            pinescript_url or final_url,
                        )
                    else:
                        candidate["pinescript_crawl_message"] = (
                            "TradingView PineScript source was not found after opening the source code view."
                        )
                        self._emit_rendered_crawl_progress(
                            f"TradingView PineScript was not captured for {url}: {candidate['pinescript_crawl_message']}"
                        )
                        LOGGER.info(
                            "TradingView PineScript was not captured for %s: %s",
                            url,
                            candidate["pinescript_crawl_message"],
                        )
                if source_type == "tradingview" and self._looks_truncated(summary):
                    candidate["crawl_message"] = (
                        "Rendered text still appears truncated; configure STRATEGY_STUDIO_CRAWLER_CDP_URL "
                        "to connect to a logged-in host browser for login-gated TradingView pages."
                    )
                if source_type == "tradingview":
                    self._emit_rendered_crawl_progress(
                        f"completed TradingView rendered crawl for {url}: description={bool(summary)}, pinescript={bool(candidate.get('pinescript'))}"
                    )
                    LOGGER.info(
                        "Completed TradingView rendered crawl for %s: description=%s pinescript=%s",
                        url,
                        bool(summary),
                        bool(candidate.get("pinescript")),
                    )
                return candidate
            finally:
                self._close_rendered_browser_resources(
                    page=page,
                    context=context,
                    browser=browser,
                    close_context=not connected_over_cdp,
                )

    @staticmethod
    def _browser_user_agent() -> str:
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/123.0.0.0 Safari/537.36"
        )

    @staticmethod
    def _env_bool(name: str, *, default: bool) -> bool:
        raw_value = os.environ.get(name)
        if raw_value is None or not raw_value.strip():
            return default
        normalized = raw_value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
        LOGGER.warning("Invalid %s=%r; using default %s", name, raw_value, default)
        return default

    @staticmethod
    def _close_rendered_browser_resources(
        *,
        page: Any,
        context: Any,
        browser: Any,
        close_context: bool,
    ) -> None:
        if page is not None:
            try:
                page.close()
            except Exception:
                pass
        if context is not None and close_context:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

    @staticmethod
    def _route_lightweight_render_request(route: Any) -> None:
        try:
            resource_type = route.request.resource_type
            if resource_type in {"font", "image", "media", "stylesheet"}:
                route.abort()
                return
            route.continue_()
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass

    @staticmethod
    def _expand_rendered_page(page: Any) -> None:
        labels = (
            "Show more",
            "Read more",
            "See more",
            "展开",
            "显示更多",
        )
        scopes = (
            "article",
            "main",
            "[data-name*='description' i]",
            "[class*='description' i]",
            "[class*='content' i]",
            "[class*='body' i]",
        )
        for label in labels:
            for scope in scopes:
                for selector in (
                    f"{scope} button:has-text('{label}')",
                    f"{scope} a:has-text('{label}')",
                    f"{scope} [role='button']:has-text('{label}')",
                ):
                    try:
                        locator = page.locator(selector).first
                        if locator.count():
                            locator.click(timeout=1000)
                            page.wait_for_timeout(800)
                            return
                    except Exception:
                        continue

    def _best_rendered_text(self, page: Any) -> str:
        selectors = (
            "article",
            "main",
            "[data-name*='description' i]",
            "[class*='description' i]",
            "[class*='content' i]",
            "[class*='body' i]",
            "body",
        )
        candidates: list[str] = []
        for selector in selectors:
            try:
                locators = page.locator(selector)
                count = min(locators.count(), 8)
                for index in range(count):
                    text = self._clean_text(locators.nth(index).inner_text(timeout=1500))
                    if len(text) >= 120:
                        candidates.append(text)
            except Exception:
                continue
        if not candidates:
            try:
                text = self._clean_text(page.locator("body").inner_text(timeout=3000))
            except Exception:
                return ""
            return text
        candidates.sort(key=lambda value: (self._rendered_text_score(value), len(value)), reverse=True)
        return candidates[0]

    @staticmethod
    def _rendered_text_score(value: str) -> int:
        lowered = value.lower()
        penalty_terms = ("cookie", "sign in", "log in", "navigation", "subscribe")
        penalty = sum(lowered.count(term) for term in penalty_terms) * 250
        return max(len(value) - penalty, 0)

    @staticmethod
    def _looks_truncated(value: str) -> bool:
        text = value.strip()
        return text.endswith("...") or text.endswith("…") or " / ..." in text[-120:]

    def _rendered_page_snapshot(self, page: Any, fallback_url: str) -> tuple[str, str, str]:
        title = self._clean_text(page.title() or fallback_url) or fallback_url
        body_text = self._best_rendered_text(page)
        final_url = str(page.url or "")
        return title, body_text, final_url

    def _prepare_rendered_page_for_snapshot(self, page: Any, *, scroll_steps: int = 2) -> None:
        self._expand_rendered_page(page)
        mouse = getattr(page, "mouse", None)
        if mouse is None or not hasattr(mouse, "wheel"):
            return
        for _ in range(scroll_steps):
            mouse.wheel(0, 1800)
            page.wait_for_timeout(700)

    def _wait_for_rendered_page_ready(self, page: Any, *, source_type: str, requested_url: str) -> None:
        if source_type != "tradingview":
            return
        if not hasattr(page, "locator"):
            return
        selectors = (
            "[data-name*='description' i]",
            "[class*='description' i]",
            "[data-name*='script' i]",
            "[class*='script' i]",
            "a[href*='source' i]",
            "a[href*='pine' i]",
            "a[href*='code' i]",
            "button[aria-label*='source' i]",
            "button[aria-label*='pine' i]",
            "button[aria-label*='code' i]",
            "[role='button'][aria-label*='source' i]",
            "[role='button'][aria-label*='pine' i]",
            "[role='button'][aria-label*='code' i]",
            "[title*='source' i]",
            "[title*='pine' i]",
            "[title*='code' i]",
            ".cm-line",
            ".view-line",
            "pre",
            "code",
        )
        deadline = datetime.now(UTC).timestamp() + 12
        while datetime.now(UTC).timestamp() < deadline:
            if self._rendered_page_has_selector(page, selectors):
                self._emit_rendered_crawl_progress(f"TradingView page content is ready for {requested_url}")
                return
            try:
                page.wait_for_timeout(700)
            except Exception:
                return
        self._emit_rendered_crawl_progress(
            f"Timed out waiting for TradingView content/source entry; continuing snapshot for {requested_url}"
        )

    @staticmethod
    def _rendered_page_has_selector(page: Any, selectors: tuple[str, ...]) -> bool:
        for selector in selectors:
            try:
                locator = page.locator(selector)
                if locator.count():
                    return True
            except Exception:
                continue
        return False

    def _reload_rendered_crawl_page_in_new_tab(
        self,
        context: Any | None,
        *,
        source_type: str,
        requested_url: str,
        reason: str,
    ) -> tuple[Any, str, str, str] | None:
        if context is None:
            return None
        self._emit_rendered_crawl_progress(
            f"TradingView opened an unexpected page; opening a new tab for {requested_url}: {reason}"
        )
        page = None
        try:
            page = context.new_page()
            if hasattr(page, "set_default_timeout"):
                page.set_default_timeout(5000 if source_type == "tradingview" else 15000)
            page.goto(requested_url, wait_until="domcontentloaded", timeout=30000 if source_type == "tradingview" else 45000)
            self._wait_for_rendered_page_ready(page, source_type=source_type, requested_url=requested_url)
            page.wait_for_timeout(2500)
            self._prepare_rendered_page_for_snapshot(
                page,
                scroll_steps=0 if source_type == "tradingview" else 4,
            )
            title, body_text, final_url = self._rendered_page_snapshot(page, requested_url)
            self._emit_rendered_crawl_progress(f"reloaded crawl page in a new tab for {requested_url}")
            return page, title, body_text, final_url
        except PlaywrightTimeoutError:
            if source_type == "tradingview":
                LOGGER.warning(
                    "Timed out reloading TradingView crawl page in a new tab; waiting for manual intervention: %s",
                    requested_url,
                )
                self._emit_rendered_crawl_progress(
                    f"timed out reloading TradingView crawl page in a new tab for {requested_url}; waiting for manual browser intervention"
                )
            else:
                LOGGER.exception("Failed to reload rendered crawl page in a new tab for %s", requested_url)
            self._close_rendered_page(page)
            return None
        except Exception:
            LOGGER.exception("Failed to reload rendered crawl page in a new tab for %s", requested_url)
            self._emit_rendered_crawl_progress(
                f"failed to reload crawl page in a new tab for {requested_url}; waiting for manual browser intervention"
            )
            self._close_rendered_page(page)
            return None

    @staticmethod
    def _close_rendered_page(page: Any | None) -> None:
        if page is None:
            return
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return
        except Exception:
            pass
        try:
            page.close()
        except Exception:
            pass

    def _fetch_tradingview_pinescript_from_rendered_page(
        self,
        page: Any,
        *,
        context: Any | None,
        requested_url: str,
    ) -> tuple[str | None, str | None]:
        existing = self._extract_tradingview_pinescript_from_page(page)
        if existing:
            self._emit_rendered_crawl_progress(f"fetched TradingView PineScript source from current page for {requested_url}")
            return existing, str(getattr(page, "url", "") or requested_url)

        pine_facade_urls: list[str] = []

        def on_response(response: Any) -> None:
            url = str(getattr(response, "url", "") or "")
            if "pine-facade.tradingview.com/pine-facade/get/" not in url:
                return
            pine_facade_urls.append(url)
            self._emit_rendered_crawl_progress(f"captured TradingView PineScript API response for {requested_url}")

        try:
            page.on("response", on_response)
        except Exception:
            on_response = None  # type: ignore[assignment]
        before_pages = list(getattr(context, "pages", []) or []) if context is not None else []
        try:
            if not self._click_tradingview_source_code_entry(page):
                self._emit_rendered_crawl_progress(f"TradingView PineScript source control was not found for {requested_url}")
                return None, None
            self._emit_rendered_crawl_progress(f"opened TradingView source code view; waiting for PineScript source for {requested_url}")
            pinescript, source_page = self._wait_for_tradingview_pinescript_source(
                page,
                context=context,
                before_pages=before_pages,
                requested_url=requested_url,
                pine_facade_urls=pine_facade_urls,
                timeout_seconds=60,
            )
            if not pinescript:
                self._emit_rendered_crawl_progress(f"TradingView PineScript source did not appear before timeout for {requested_url}")
                return None, None
            self._emit_rendered_crawl_progress(f"fetched TradingView PineScript source for {requested_url}")
            return pinescript, str(getattr(source_page, "url", "") or requested_url)
        finally:
            if on_response is not None:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass

    def _wait_for_tradingview_pinescript_source(
        self,
        page: Any,
        *,
        context: Any | None,
        before_pages: list[Any],
        requested_url: str,
        pine_facade_urls: list[str],
        timeout_seconds: float,
    ) -> tuple[str | None, Any]:
        deadline = datetime.now(UTC).timestamp() + timeout_seconds
        last_page = page
        fetched_pine_facade_urls: set[str] = set()
        while datetime.now(UTC).timestamp() < deadline:
            for pine_facade_url in list(pine_facade_urls):
                if pine_facade_url in fetched_pine_facade_urls:
                    continue
                fetched_pine_facade_urls.add(pine_facade_url)
                pinescript = self._fetch_tradingview_pinescript_from_facade_url(pine_facade_url)
                if pinescript:
                    self._emit_rendered_crawl_progress(
                        f"fetched TradingView PineScript source from pine-facade for {requested_url}"
                    )
                    return pinescript, last_page
            pages = list(getattr(context, "pages", []) or []) if context is not None else []
            new_pages = [candidate for candidate in pages if candidate not in before_pages]
            candidates = list(reversed(new_pages)) + [page]
            seen: set[int] = set()
            for candidate_page in candidates:
                marker = id(candidate_page)
                if marker in seen:
                    continue
                seen.add(marker)
                last_page = candidate_page
                pinescript = self._extract_tradingview_pinescript_from_page(candidate_page)
                if pinescript:
                    return pinescript, candidate_page
                pinescript = self._copy_tradingview_pinescript_from_page(candidate_page)
                if pinescript:
                    return pinescript, candidate_page
            try:
                last_page.wait_for_timeout(700)
            except Exception:
                try:
                    page.wait_for_timeout(700)
                except Exception:
                    break
        return None, last_page

    @staticmethod
    def _click_tradingview_source_code_entry(page: Any) -> bool:
        labels = (
            "Source code",
            "Pine source",
            "Pine Script",
            "Open-source script",
            "Open script",
            "View source",
            "源码",
            "源代码",
        )
        scopes = (
            "article",
            "main",
            "[data-name*='script' i]",
            "[class*='script' i]",
            "[class*='content' i]",
        )
        attribute_selectors = (
            "button#code[role='tab']",
            "#code[role='tab']",
            "#code",
            "#code > span",
            "[data-name='code']",
            "[data-name='source']",
            "[data-name='pine']",
            "a[href*='pine' i]",
            "button[aria-label*='source' i]",
            "button[aria-label*='pine' i]",
            "[role='button'][aria-label*='source' i]",
            "[role='button'][aria-label*='pine' i]",
            "[title*='source' i]",
            "[title*='pine' i]",
            "[data-name*='source' i]",
            "[data-name*='pine' i]",
        )
        for selector in attribute_selectors:
            try:
                locator = page.locator(selector).first
                if locator.count():
                    StudioResearchService._click_rendered_locator(locator, page)
                    return True
            except Exception:
                continue
        for label in labels:
            for scope in scopes:
                for selector in (
                    f"{scope} a:has-text('{label}')",
                    f"{scope} button:has-text('{label}')",
                    f"{scope} [role='button']:has-text('{label}')",
                    f"{scope} [role='tab']:has-text('{label}')",
                ):
                    try:
                        locator = page.locator(selector).first
                        if locator.count():
                            StudioResearchService._click_rendered_locator(locator, page)
                            return True
                    except Exception:
                        continue
        return False

    @staticmethod
    def _click_rendered_locator(locator: Any, page: Any) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        try:
            box = locator.bounding_box(timeout=1500)
        except Exception:
            box = None
        if box:
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            return
        locator.click(timeout=1500, force=True)

    def _fetch_tradingview_pinescript_from_facade_url(self, url: str) -> str | None:
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": self._browser_user_agent(),
                    "Accept": "application/json,text/plain,*/*",
                },
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8", errors="replace"))
        except Exception:
            LOGGER.debug("Failed to fetch TradingView pine-facade source: %s", url, exc_info=True)
            return None
        if not isinstance(payload, dict):
            return None
        source = self._clean_pinescript_text(str(payload.get("source") or ""))
        return source if self._looks_like_pinescript(source) else None

    def _copy_tradingview_pinescript_from_page(self, page: Any) -> str | None:
        selectors = (
            "#tv-content > div > div > div > div.headerAndMedia-IEiPukTI.headerAndMediaViewportBased-IEiPukTI > div.media-IEiPukTI > section > div.contentTabs-EGMvh82t > div.contentTab-EGMvh82t.contentTabVisible-EGMvh82t > div > header > button > span",
            "div.contentTabVisible-EGMvh82t header button",
            "[class*='contentTabVisible'] header button",
            "button[aria-label*='copy' i]",
            "button[title*='copy' i]",
        )
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if not locator.count():
                    continue
                self._emit_rendered_crawl_progress("clicked TradingView PineScript copy button")
                self._click_rendered_locator(locator, page)
                page.wait_for_timeout(500)
                text = page.evaluate("navigator.clipboard.readText()")
                pinescript = self._clean_pinescript_text(str(text or ""))
                if self._looks_like_pinescript(pinescript):
                    return pinescript
            except Exception:
                continue
        return None

    def _extract_tradingview_pinescript_from_page(self, page: Any) -> str | None:
        line_text = self._extract_tradingview_code_lines(page)
        if self._looks_like_pinescript(line_text):
            return line_text

        candidates: list[str] = []
        for selector in (
            "pre",
            "code",
            "[data-language*='pine' i]",
            "[class*='pine' i]",
            "[class*='source' i]",
            "[class*='code' i]",
            "textarea",
        ):
            try:
                locators = page.locator(selector)
                count = min(locators.count(), 12)
                for index in range(count):
                    text = self._clean_pinescript_text(locators.nth(index).inner_text(timeout=1500))
                    if self._looks_like_pinescript(text):
                        candidates.append(text)
            except Exception:
                continue
        if not candidates:
            return None
        candidates.sort(key=len, reverse=True)
        return candidates[0]

    def _extract_tradingview_code_lines(self, page: Any) -> str:
        lines: list[str] = []
        for selector in (".cm-line", ".view-line", "[class*='cm-line']", "[class*='view-line']"):
            try:
                locators = page.locator(selector)
                count = min(locators.count(), 5000)
                if count <= 0:
                    continue
                lines = [
                    self._clean_text(locators.nth(index).inner_text(timeout=1000))
                    for index in range(count)
                ]
                lines = [line for line in lines if line]
                if lines:
                    break
            except Exception:
                continue
        return self._clean_pinescript_text("\n".join(lines))

    @staticmethod
    def _clean_pinescript_text(value: str) -> str:
        text = html.unescape(str(value or "")).replace("\r\n", "\n").replace("\r", "\n")
        lines = [line.rstrip() for line in text.splitlines()]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines)

    @staticmethod
    def _looks_like_pinescript(value: str) -> bool:
        text = str(value or "").strip()
        if len(text) < 20:
            return False
        lowered = text.lower()
        return (
            "//@version=" in lowered
            or "indicator(" in lowered
            or "strategy(" in lowered
            or "study(" in lowered
        ) and any(marker in lowered for marker in ("plot(", "ta.", "input.", "alertcondition", "strategy."))

    @staticmethod
    def _crawler_manual_intervention_timeout_seconds() -> float:
        default_timeout_seconds = 120.0
        raw_value = os.environ.get(
            "STRATEGY_STUDIO_CRAWLER_MANUAL_INTERVENTION_TIMEOUT_SECONDS",
            str(int(default_timeout_seconds)),
        ).strip()
        if not raw_value:
            return default_timeout_seconds
        try:
            value = float(raw_value)
        except ValueError:
            LOGGER.warning(
                "Invalid STRATEGY_STUDIO_CRAWLER_MANUAL_INTERVENTION_TIMEOUT_SECONDS=%r; using %ss",
                raw_value,
                int(default_timeout_seconds),
            )
            return default_timeout_seconds
        if value <= 0:
            LOGGER.warning(
                "STRATEGY_STUDIO_CRAWLER_MANUAL_INTERVENTION_TIMEOUT_SECONDS=%r disables no timeout; using %ss",
                raw_value,
                int(default_timeout_seconds),
            )
            return default_timeout_seconds
        return value

    @staticmethod
    def _crawler_browser_channel() -> str | None:
        raw_value = os.environ.get("STRATEGY_STUDIO_CRAWLER_BROWSER_CHANNEL", "").strip()
        if raw_value.lower() in {"", "bundled", "chromium", "playwright"}:
            return None
        return raw_value

    def _wait_for_manual_rendered_crawl_intervention(
        self,
        page: Any,
        *,
        context: Any | None = None,
        source_type: str,
        requested_url: str,
        reason: str,
        timeout_seconds: float | None,
    ) -> tuple[str, str, str]:
        LOGGER.warning(
            "Rendered crawl needs manual browser intervention for %s: %s. "
            "Leave the browser open, complete login/verification or navigate back to the requested page, then the crawler will continue.",
            requested_url,
            reason,
        )
        self._emit_rendered_crawl_progress(f"manual browser intervention required for {requested_url}: {reason}")
        started_at = datetime.now(UTC)
        wait_iterations = 0
        auto_retry_attempted = False
        while True:
            try:
                page.wait_for_timeout(2000)
                self._prepare_rendered_page_for_snapshot(
                    page,
                    scroll_steps=0 if source_type == "tradingview" else 2,
                )
                title, body_text, final_url = self._rendered_page_snapshot(page, requested_url)
            except Exception as exc:
                recovered = self._recover_manual_intervention_page(
                    context,
                    source_type=source_type,
                    requested_url=requested_url,
                    error=exc,
                )
                if recovered is None:
                    raise RuntimeError(
                        "Manual browser intervention was interrupted because the crawler browser context was closed"
                    ) from exc
                page, title, body_text, final_url = recovered
            current_reason = self._rendered_crawl_manual_intervention_reason(
                source_type=source_type,
                requested_url=requested_url,
                final_url=final_url,
                title=title,
                body_text=body_text,
            )
            if current_reason is None:
                LOGGER.info("Manual browser intervention completed for rendered crawl: %s", requested_url)
                self._emit_rendered_crawl_progress(f"manual browser intervention completed for {requested_url}")
                return title, body_text, final_url
            wait_iterations += 1
            if wait_iterations == 1 or wait_iterations % 5 == 0:
                self._emit_rendered_crawl_progress(
                    f"waiting for manual browser intervention for {requested_url}; current page {final_url or requested_url}: {current_reason}"
                )
            if timeout_seconds is not None:
                elapsed = (datetime.now(UTC) - started_at).total_seconds()
                if elapsed >= timeout_seconds:
                    raise RuntimeError(f"Timed out waiting for manual browser intervention: {current_reason}")
            if not auto_retry_attempted and self._should_auto_retry_manual_intervention_url(
                source_type=source_type,
                requested_url=requested_url,
                final_url=final_url,
                title=title,
                body_text=body_text,
            ):
                auto_retry_attempted = True
                recovered = self._reload_rendered_crawl_page_in_new_tab(
                    context,
                    source_type=source_type,
                    requested_url=requested_url,
                    reason=current_reason,
                )
                if recovered is not None:
                    page, title, body_text, final_url = recovered
                    current_reason = self._rendered_crawl_manual_intervention_reason(
                        source_type=source_type,
                        requested_url=requested_url,
                        final_url=final_url,
                        title=title,
                        body_text=body_text,
                    )
                    if current_reason is None:
                        LOGGER.info("Manual browser intervention completed for rendered crawl: %s", requested_url)
                        self._emit_rendered_crawl_progress(f"manual browser intervention completed for {requested_url}")
                        return title, body_text, final_url

    def _recover_manual_intervention_page(
        self,
        context: Any | None,
        *,
        source_type: str,
        requested_url: str,
        error: Exception,
    ) -> tuple[Any, str, str, str] | None:
        if context is None:
            return None
        try:
            pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            if pages:
                LOGGER.warning(
                    "Manual intervention page was closed during crawl; continuing with another open browser page for %s: %s",
                    requested_url,
                    error,
                )
                self._emit_rendered_crawl_progress(
                    f"manual browser page closed; continuing with another open page for {requested_url}"
                )
                page = pages[-1]
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    pass
                self._prepare_rendered_page_for_snapshot(
                    page,
                    scroll_steps=0 if source_type == "tradingview" else 2,
                )
                title, body_text, final_url = self._rendered_page_snapshot(page, requested_url)
                return page, title, body_text, final_url
            LOGGER.warning(
                "Manual intervention page was closed during crawl; opening a new browser page for %s: %s",
                requested_url,
                error,
            )
            recovered = self._reload_rendered_crawl_page_in_new_tab(
                context,
                source_type=source_type,
                requested_url=requested_url,
                reason="manual browser page was closed",
            )
            if recovered is not None:
                self._emit_rendered_crawl_progress(f"reopened browser page for {requested_url}")
            return recovered
        except Exception:
            LOGGER.exception("Failed to recover manual intervention page for %s", requested_url)
            self._emit_rendered_crawl_progress(f"failed to recover browser page for {requested_url}; restarting browser session")
            return None

    def _should_auto_retry_manual_intervention_url(
        self,
        *,
        source_type: str,
        requested_url: str,
        final_url: str,
        title: str,
        body_text: str,
    ) -> bool:
        if source_type != "tradingview":
            return False
        if not self._same_url_without_fragment(requested_url, final_url):
            return True
        return self._is_tradingview_support_or_not_found_page(final_url, title, body_text)

    @staticmethod
    def _same_url_without_fragment(left: str, right: str) -> bool:
        try:
            left_parsed = urlparse(left)
            right_parsed = urlparse(right)
        except Exception:
            return left == right
        left_key = left_parsed._replace(fragment="", query="").geturl().rstrip("/")
        right_key = right_parsed._replace(fragment="", query="").geturl().rstrip("/")
        return left_key == right_key

    @staticmethod
    def _is_tradingview_support_or_not_found_page(final_url: str, title: str, body_text: str) -> bool:
        lowered_title = title.lower()
        lowered_body = body_text.lower()
        return (
            "help center and support" in lowered_title
            or "page not found" in lowered_title
            or "this isn't the page you're looking for" in lowered_body
            or "/support/" in final_url.lower()
        )

    @staticmethod
    def _tradingview_idea_key(url: str) -> str | None:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if not hostname.endswith("tradingview.com"):
            return None
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            return None
        if parts[0] == "v":
            return parts[1] or None
        if parts[0] == "script":
            return parts[1].split("-", 1)[0] or None
        return None

    def _rendered_crawl_manual_intervention_reason(
        self,
        *,
        source_type: str,
        requested_url: str,
        final_url: str,
        title: str,
        body_text: str,
    ) -> str | None:
        reason = self._rendered_crawl_failure_reason(
            source_type=source_type,
            requested_url=requested_url,
            final_url=final_url,
            title=title,
            body_text=body_text,
        )
        if reason is None:
            return None
        if source_type == "tradingview":
            return reason
        requested_host = (urlparse(requested_url).hostname or "").lower()
        final_host = (urlparse(final_url).hostname or "").lower()
        if final_host and requested_host and final_host != requested_host:
            return reason
        return None

    def _validate_rendered_crawl_result(
        self,
        *,
        source_type: str,
        requested_url: str,
        final_url: str,
        title: str,
        body_text: str,
    ) -> None:
        reason = self._rendered_crawl_failure_reason(
            source_type=source_type,
            requested_url=requested_url,
            final_url=final_url,
            title=title,
            body_text=body_text,
        )
        if reason is not None:
            raise RuntimeError(reason)

    def _rendered_crawl_failure_reason(
        self,
        *,
        source_type: str,
        requested_url: str,
        final_url: str,
        title: str,
        body_text: str,
    ) -> str | None:
        requested_host = (urlparse(requested_url).hostname or "").lower()
        final_host = (urlparse(final_url).hostname or "").lower()
        if final_host and requested_host and final_host != requested_host:
            return f"crawler was redirected from {requested_host} to {final_host}"
        lowered_title = title.lower()
        lowered_body = body_text.lower()
        if source_type == "tradingview":
            requested_idea_key = self._tradingview_idea_key(requested_url)
            final_idea_key = self._tradingview_idea_key(final_url)
            if requested_idea_key and final_idea_key and requested_idea_key == final_idea_key:
                return None
            requested_url_normalized = self._normalize_candidate_url(source_type, requested_url).rstrip("/")
            final_url_normalized = self._normalize_candidate_url(source_type, final_url).rstrip("/")
            if final_url_normalized and requested_url_normalized and final_url_normalized != requested_url_normalized:
                return f"TradingView browser navigated from {requested_url_normalized} to {final_url_normalized}"
            if (
                "help center and support" in lowered_title
                or "page not found" in lowered_title
                or "this isn't the page you're looking for" in lowered_body
                or "/support/" in final_url.lower()
            ):
                return "TradingView returned a help/not-found page instead of the requested idea page"
            if any(marker in lowered_body for marker in ("verify you are human", "access denied", "captcha")):
                return "TradingView anti-bot verification blocked the crawler"
        return None

    @staticmethod
    def _is_http_url(value: str) -> bool:
        try:
            parsed = urlparse(value)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    @staticmethod
    def _infer_source_type_from_url(url: str) -> str:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in {"github.com", "www.github.com"}:
            return "github"
        if host.endswith("youtube.com") or host == "youtu.be":
            return "youtube"
        if host.endswith("reddit.com"):
            return "reddit"
        if host.endswith("tradingview.com"):
            return "tradingview"
        return "website"

    @staticmethod
    def _extract_html_title(html_text: str) -> str | None:
        match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
        if match is None:
            return None
        return re.sub(r"\s+", " ", html.unescape(match.group(1))).strip() or None

    @staticmethod
    def _extract_html_description(html_text: str) -> str | None:
        for pattern in (
            r"<meta[^>]+name=[\"']description[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+property=[\"']og:description[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+name=[\"']description[\"']",
            r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+property=[\"']og:description[\"']",
        ):
            match = re.search(pattern, html_text, flags=re.IGNORECASE | re.DOTALL)
            if match is not None:
                return re.sub(r"\s+", " ", html.unescape(match.group(1))).strip() or None
        return None

    @staticmethod
    def _youtube_metadata_from_url(url: str) -> dict[str, str]:
        parsed = urlparse(url)
        video_id = parsed.path.lstrip("/") if parsed.hostname == "youtu.be" else parse_qs(parsed.query).get("v", [""])[0]
        return {"video_id": video_id} if video_id else {}

    def _enrich_github_candidate_with_readme(self, candidate: dict[str, Any]) -> dict[str, Any]:
        url = str(candidate.get("url") or "").strip()
        repo = self._parse_github_repo_url(url)
        if repo is None:
            return candidate
        owner, name = repo
        readme = self._fetch_github_readme_markdown(owner, name)
        if readme is None:
            return candidate
        enriched = dict(candidate)
        enriched["github_readme_markdown"] = readme["markdown"]
        enriched["github_readme_fetched_at"] = datetime.now(UTC).isoformat()
        enriched["github_readme_url"] = readme["url"]
        summary = str(enriched.get("summary") or enriched.get("title") or "").strip()
        if summary:
            enriched["summary"] = f"{summary}\n\nREADME:\n{readme['markdown'][:6000]}"
        return enriched

    @staticmethod
    def _parse_github_repo_url(url: str) -> tuple[str, str] | None:
        try:
            parsed = urlparse(url)
        except ValueError:
            return None
        if parsed.hostname not in {"github.com", "www.github.com"}:
            return None
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            return None
        owner, name = parts[0], parts[1]
        if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", name):
            return None
        return owner, name.removesuffix(".git")

    @staticmethod
    def _fetch_github_readme_markdown(owner: str, repo: str) -> dict[str, str] | None:
        api_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
        request = urllib.request.Request(
            api_url,
            headers={
                "User-Agent": "AlgoTraderStrategyStudio/1.0",
                "Accept": "application/vnd.github.raw",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(512_000)
                final_url = str(response.geturl() or api_url)
        except (urllib.error.URLError, TimeoutError, ValueError):
            return None
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        return {"markdown": text[:200_000], "url": final_url}

    @staticmethod
    def _looks_like_feed_url(url: str) -> bool:
        lowered = url.lower()
        return lowered.endswith(".rss") or "/rss" in lowered or "feed" in lowered

    def _fetch_rendered_collect_page(self, url: str) -> str | None:
        if sync_playwright is None:
            raise RuntimeError("playwright is not installed in the Strategy Studio service container")
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/123.0.0.0 Safari/537.36"
                    ),
                    locale="en-US",
                    timezone_id="America/New_York",
                    viewport={"width": 1440, "height": 1100},
                )
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
                content = page.content()
                browser.close()
                return content
        except Exception as exc:
            raise RuntimeError(f"chromium collector failed: {exc}") from exc

    def _parse_feed_candidates(self, source_type: str, base_url: str, text: str, limit: int) -> list[dict[str, Any]]:
        root = ET.fromstring(text)
        candidates: list[dict[str, Any]] = []
        nodes = list(root.findall(".//item"))
        if not nodes:
            nodes = list(root.findall(".//{http://www.w3.org/2005/Atom}entry"))
        for node in nodes[:limit]:
            title = self._child_text(node, "title") or self._child_text(node, "{http://www.w3.org/2005/Atom}title")
            link = self._child_text(node, "link")
            atom_link = node.find("{http://www.w3.org/2005/Atom}link")
            if not link and atom_link is not None:
                link = atom_link.attrib.get("href")
            summary = (
                self._child_text(node, "{http://purl.org/rss/1.0/modules/content/}encoded")
                or self._child_text(node, "content")
                or self._child_text(node, "{http://www.w3.org/2005/Atom}content")
                or self._child_text(node, "description")
                or self._child_text(node, "summary")
                or self._child_text(node, "{http://www.w3.org/2005/Atom}summary")
                or title
            )
            published = (
                self._child_text(node, "pubDate")
                or self._child_text(node, "published")
                or self._child_text(node, "{http://www.w3.org/2005/Atom}published")
            )
            candidates.append(
                {
                    "title": self._clean_text(title or f"{source_type} strategy idea"),
                    "url": urljoin(base_url, str(link or "")) if link else base_url,
                    "summary": self._clean_text(summary or ""),
                    "published_at": self._parse_published_at(published),
                    "author": self._child_text(node, "author"),
                    "media_urls": self._extract_feed_media_urls(node, summary or "", base_url),
                }
            )
        return [candidate for candidate in candidates if candidate.get("title")]

    def _parse_html_candidates(self, source_type: str, base_url: str, text: str, limit: int) -> list[dict[str, Any]]:
        if source_type == "youtube":
            return self._parse_youtube_candidates(base_url, text, limit)
        title_matches = re.findall(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", text, flags=re.IGNORECASE | re.DOTALL)
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for href, raw_title in title_matches:
            title = self._clean_text(raw_title)
            full_url = self._normalize_candidate_url(source_type, urljoin(base_url, html.unescape(href)))
            if not self._is_candidate_link(source_type, href, title):
                continue
            dedup_key = full_url if source_type == "tradingview" else f"{title}|{full_url}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            candidates.append(
                {
                    "title": title[:180],
                    "url": full_url,
                    "summary": title[:280],
                    "published_at": None,
                    "author": None,
                    "media_urls": [],
                }
            )
            if len(candidates) >= limit:
                break
        return candidates

    def _parse_youtube_candidates(self, base_url: str, text: str, limit: int) -> list[dict[str, Any]]:
        payloads = self._extract_youtube_initial_data(text)
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for payload in payloads:
            for renderer in self._iter_youtube_video_renderers(payload):
                video_id = str(renderer.get("videoId") or "").strip()
                title = self._youtube_text(renderer.get("title"))
                if not video_id or not title or self._is_bad_youtube_title(title):
                    continue
                url = f"https://www.youtube.com/watch?v={video_id}"
                if url in seen:
                    continue
                seen.add(url)
                duration = self._youtube_text(renderer.get("lengthText")) or None
                candidates.append(
                    {
                        "title": title[:180],
                        "url": url,
                        "summary": title[:280],
                        "published_at": None,
                        "author": self._youtube_text(renderer.get("ownerText")) or self._youtube_text(renderer.get("shortBylineText")),
                        "media_urls": [],
                        "video_id": video_id,
                        "duration": duration,
                    }
                )
                if len(candidates) >= limit:
                    return candidates
        if candidates:
            return candidates
        return self._parse_youtube_anchor_candidates(base_url, text, limit)

    def _parse_youtube_anchor_candidates(self, base_url: str, text: str, limit: int) -> list[dict[str, Any]]:
        matches = re.findall(r"<a[^>]+href=[\"']([^\"']*?/watch\?[^\"']*?v=[^\"'&]+[^\"']*)[\"'][^>]*>(.*?)</a>", text, flags=re.IGNORECASE | re.DOTALL)
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for href, raw_title in matches:
            title = self._clean_youtube_title(raw_title)
            url = self._normalize_candidate_url("youtube", urljoin(base_url, html.unescape(href)))
            video_id = self._youtube_video_id(url)
            if not video_id or not title or self._is_bad_youtube_title(title) or url in seen:
                continue
            seen.add(url)
            candidates.append(
                {
                    "title": title[:180],
                    "url": url,
                    "summary": title[:280],
                    "published_at": None,
                    "author": None,
                    "media_urls": [],
                    "video_id": video_id,
                    "duration": None,
                }
            )
            if len(candidates) >= limit:
                break
        return candidates

    @staticmethod
    def _extract_youtube_initial_data(text: str) -> list[Any]:
        payloads: list[Any] = []
        for pattern in (r"ytInitialData\s*=\s*({.+?});</script>", r"window\[[\"']ytInitialData[\"']\]\s*=\s*({.+?});"):
            for match in re.finditer(pattern, text, flags=re.DOTALL):
                try:
                    payloads.append(json.loads(match.group(1)))
                except json.JSONDecodeError:
                    continue
        return payloads

    def _iter_youtube_video_renderers(self, value: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        stack = [value]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                for key in ("videoRenderer", "compactVideoRenderer", "gridVideoRenderer", "reelItemRenderer"):
                    renderer = current.get(key)
                    if isinstance(renderer, dict):
                        found.append(renderer)
                stack.extend(current.values())
            elif isinstance(current, list):
                stack.extend(current)
        return found

    @staticmethod
    def _youtube_text(value: Any) -> str | None:
        if isinstance(value, str):
            return value.strip() or None
        if not isinstance(value, dict):
            return None
        if isinstance(value.get("simpleText"), str):
            return value["simpleText"].strip() or None
        runs = value.get("runs")
        if isinstance(runs, list):
            text = "".join(str(item.get("text") or "") for item in runs if isinstance(item, dict)).strip()
            return text or None
        return None

    def _clean_youtube_title(self, raw_title: str) -> str:
        title = self._clean_text(raw_title)
        title = re.sub(r"^\d{1,2}:\d{2}(?::\d{2})?\s+", "", title)
        title = re.sub(r"\s+\d{1,2}:\d{2}(?::\d{2})?$", "", title)
        return title.strip()

    @staticmethod
    def _is_bad_youtube_title(title: str) -> bool:
        cleaned = title.strip().lower()
        return cleaned in {"now playing", "play all", "mix"} or cleaned.endswith(" now playing")

    @staticmethod
    def _youtube_video_id(url: str) -> str | None:
        parsed = urlparse(url)
        if parsed.netloc.endswith("youtu.be"):
            return parsed.path.strip("/") or None
        values = parse_qs(parsed.query).get("v") or []
        return values[0] if values else None

    def _normalize_candidate_url(self, source_type: str, url: str) -> str:
        if source_type == "tradingview":
            parsed = urlparse(url)
            if parsed.hostname and parsed.hostname.endswith("tradingview.com") and parsed.path.startswith("/script/"):
                path = parsed.path if parsed.path.endswith("/") else f"{parsed.path}/"
                return urlunparse(("https", "www.tradingview.com", path, "", "", ""))
            return url
        if source_type != "youtube":
            return url
        video_id = self._youtube_video_id(url)
        return f"https://www.youtube.com/watch?v={video_id}" if video_id else url

    @classmethod
    def _source_identity_key(cls, source_type: str, url: str) -> str | None:
        """Return the platform-owned identity used for durable source de-duplication."""
        normalized_url = str(url or "").strip()
        if not normalized_url:
            return None
        if source_type == "youtube":
            video_id = cls._youtube_video_id(normalized_url)
            return f"youtube:{video_id.lower()}" if video_id else None
        if source_type == "github":
            repository = cls._parse_github_repo_url(normalized_url)
            if repository is None:
                return None
            owner, name = repository
            return f"github:{owner.lower()}/{name.lower()}"
        if source_type == "tradingview":
            idea_key = cls._tradingview_idea_key(normalized_url)
            return f"tradingview:{idea_key.lower()}" if idea_key else None
        if source_type == "reddit":
            parsed = urlparse(normalized_url)
            hostname = (parsed.hostname or "").lower()
            parts = [part for part in parsed.path.split("/") if part]
            post_id: str | None = None
            if hostname == "redd.it" and parts:
                post_id = parts[0]
            else:
                for index, part in enumerate(parts[:-1]):
                    if part.lower() == "comments":
                        post_id = parts[index + 1]
                        break
            if post_id and re.fullmatch(r"[a-z0-9]+", post_id, flags=re.IGNORECASE):
                return f"reddit:{post_id.lower()}"
        return None

    def _enrich_youtube_candidate_with_subtitles(self, candidate: dict[str, Any]) -> dict[str, Any]:
        url = str(candidate.get("url") or "").strip()
        if not url:
            return candidate
        command = self._resolve_youtube_caption_command()
        if not command:
            candidate["subtitle_source"] = "missing_command"
            return candidate
        try:
            metadata = self._download_youtube_metadata(command, url)
        except Exception as exc:
            candidate["metadata_source"] = f"failed: {exc}"
        else:
            metadata_candidate = self._youtube_metadata_candidate(metadata, url)
            if metadata_candidate.get("title"):
                candidate["title"] = metadata_candidate["title"]
            if metadata_candidate.get("summary"):
                candidate["summary"] = metadata_candidate["summary"]
            for key in ("author", "published_at", "duration", "media_urls", "video_id"):
                if metadata_candidate.get(key):
                    candidate[key] = metadata_candidate[key]
            candidate["metadata_source"] = command
        try:
            subtitle = self._download_youtube_subtitle(command, url)
        except Exception as exc:
            candidate["subtitle_source"] = f"failed: {exc}"
            return candidate
        if subtitle:
            candidate["subtitle_text"] = subtitle["text"]
            candidate["subtitle_language"] = subtitle["language"]
            candidate["subtitle_format"] = subtitle["format"]
            candidate["subtitle_source"] = command
        return candidate

    @classmethod
    def _resolve_youtube_caption_command(cls) -> str | None:
        for env_name in _YOUTUBE_COMMAND_ENV_VARS:
            configured = os.environ.get(env_name, "").strip()
            if not configured:
                continue
            candidates: list[Path] = []
            for item in configured.split(os.pathsep):
                value = item.strip()
                if not value:
                    continue
                path = Path(value).expanduser()
                candidates.append(path / "yt-dlp" if path.is_dir() else path)
            for candidate in candidates:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
                resolved = shutil.which(str(candidate))
                if resolved:
                    return resolved
        return next((item for item in _YOUTUBE_CAPTION_COMMANDS if shutil.which(item)), None)

    def _download_youtube_subtitle(self, command: str, url: str) -> dict[str, str] | None:
        with tempfile.TemporaryDirectory(prefix="studio-youtube-subs-") as tmp_dir:
            output = str(Path(tmp_dir) / "subtitle")
            subtitle_lang = self._youtube_target_subtitle_lang(command, url)
            result = subprocess.run(
                self._youtube_subtitle_args(command, output, url, subtitle_lang),
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout or "subtitle download failed").strip()[-500:])
            return self._subtitle_from_download_dir(Path(tmp_dir))

    def _download_youtube_metadata(self, command: str, url: str) -> dict[str, Any]:
        result = subprocess.run(
            self._youtube_metadata_args(command, url),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "metadata extraction failed").strip()[-500:])
        try:
            metadata = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("yt-dlp metadata was not valid JSON") from exc
        if not isinstance(metadata, dict):
            raise RuntimeError("yt-dlp metadata did not return an object")
        return metadata

    async def _download_youtube_metadata_async(
        self,
        command: str,
        url: str,
        *,
        progress_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        args = self._youtube_metadata_args(command, url)
        if progress_callback is not None:
            await progress_callback(
                f"running yt-dlp metadata command: {self._youtube_subtitle_command_display(args)}"
            )
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            message = (stderr or stdout or b"metadata extraction failed").decode("utf-8", errors="replace")
            if progress_callback is not None:
                await progress_callback(f"yt-dlp metadata command failed with exit code {process.returncode}: {message.strip()[-500:]}")
            raise RuntimeError(message.strip()[-500:])
        try:
            metadata = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError as exc:
            if progress_callback is not None:
                await progress_callback("yt-dlp metadata was not valid JSON")
            raise RuntimeError("yt-dlp metadata was not valid JSON") from exc
        if not isinstance(metadata, dict):
            raise RuntimeError("yt-dlp metadata did not return an object")
        return metadata

    async def _download_youtube_subtitle_async(
        self,
        command: str,
        url: str,
        *,
        progress_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, str] | None:
        with tempfile.TemporaryDirectory(prefix="studio-youtube-subs-") as tmp_dir:
            output = str(Path(tmp_dir) / "subtitle")
            subtitle_lang = await self._youtube_target_subtitle_lang_async(
                command,
                url,
                progress_callback=progress_callback,
            )
            args = self._youtube_subtitle_args(command, output, url, subtitle_lang)
            if progress_callback is not None:
                await progress_callback(
                    f"running yt-dlp subtitle command: {self._youtube_subtitle_command_display(args)}"
                )
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []

            async def collect_stream(stream: asyncio.StreamReader | None, chunks: list[bytes], label: str) -> None:
                if stream is None:
                    return
                emitted = 0
                while True:
                    line = await stream.readline()
                    if not line:
                        return
                    chunks.append(line)
                    message = line.decode("utf-8", errors="replace").strip()
                    if not message or progress_callback is None:
                        continue
                    emitted += 1
                    if emitted <= 40 or emitted % 10 == 0:
                        await progress_callback(f"yt-dlp {label}: {message[-500:]}")

            await asyncio.gather(
                collect_stream(process.stdout, stdout_chunks, "stdout"),
                collect_stream(process.stderr, stderr_chunks, "stderr"),
            )
            return_code = await process.wait()
            stdout = b"".join(stdout_chunks)
            stderr = b"".join(stderr_chunks)
            if return_code != 0:
                message = (stderr or stdout or b"subtitle download failed").decode("utf-8", errors="replace")
                if progress_callback is not None:
                    await progress_callback(f"yt-dlp subtitle command failed with exit code {return_code}: {message.strip()[-500:]}")
                raise RuntimeError(message.strip()[-500:])
            subtitle = self._subtitle_from_download_dir(Path(tmp_dir))
            if progress_callback is not None:
                files = ", ".join(item.name for item in sorted(Path(tmp_dir).glob("subtitle.*"))) or "none"
                await progress_callback(f"yt-dlp subtitle files: {files}")
            return subtitle

    def _youtube_target_subtitle_lang(self, command: str, url: str) -> str:
        result = subprocess.run(
            self._youtube_metadata_args(command, url),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return _YOUTUBE_DEFAULT_SUBTITLE_LANG
        try:
            metadata = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            return _YOUTUBE_DEFAULT_SUBTITLE_LANG
        return self._youtube_target_subtitle_lang_from_metadata(metadata)

    async def _youtube_target_subtitle_lang_async(
        self,
        command: str,
        url: str,
        *,
        progress_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        args = self._youtube_metadata_args(command, url)
        if progress_callback is not None:
            await progress_callback(
                f"running yt-dlp metadata command: {self._youtube_subtitle_command_display(args)}"
            )
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            message = (stderr or stdout or b"metadata extraction failed").decode("utf-8", errors="replace")
            if progress_callback is not None:
                await progress_callback(
                    "yt-dlp metadata command failed; using English subtitles: "
                    f"{message.strip()[-500:]}"
                )
            return _YOUTUBE_DEFAULT_SUBTITLE_LANG
        try:
            metadata = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError:
            if progress_callback is not None:
                await progress_callback("yt-dlp metadata was not valid JSON; using English subtitles")
            return _YOUTUBE_DEFAULT_SUBTITLE_LANG
        subtitle_lang = self._youtube_target_subtitle_lang_from_metadata(metadata)
        if progress_callback is not None:
            await progress_callback(f"selected YouTube subtitle language: {subtitle_lang}")
        return subtitle_lang

    @staticmethod
    def _youtube_metadata_args(command: str, url: str) -> list[str]:
        return [
            command,
            "--ignore-no-formats-error",
            "--skip-download",
            "--dump-single-json",
            url,
        ]

    def _youtube_metadata_candidate(self, metadata: dict[str, Any], url: str) -> dict[str, Any]:
        title = self._clean_youtube_title(str(metadata.get("title") or "").strip())
        description = self._clean_youtube_description(str(metadata.get("description") or "").strip())
        candidate: dict[str, Any] = {
            **self._youtube_metadata_from_url(url),
            "summary": description,
            "published_at": self._youtube_published_at_from_metadata(metadata),
        }
        if title:
            candidate["title"] = title
        author = str(metadata.get("uploader") or metadata.get("channel") or "").strip()
        if author:
            candidate["author"] = author
        duration = metadata.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            candidate["duration"] = int(duration)
        thumbnail = str(metadata.get("thumbnail") or "").strip()
        if thumbnail:
            candidate["media_urls"] = [thumbnail]
        return candidate

    @staticmethod
    def _clean_youtube_description(raw_description: str) -> str:
        text = html.unescape(raw_description).replace("\r\n", "\n").replace("\r", "\n")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
        compact: list[str] = []
        previous_blank = False
        for line in lines:
            if not line:
                if compact and not previous_blank:
                    compact.append("")
                previous_blank = True
                continue
            compact.append(line)
            previous_blank = False
        return "\n".join(compact).strip()[:80_000]

    @staticmethod
    def _youtube_published_at_from_metadata(metadata: dict[str, Any]) -> datetime | None:
        timestamp = metadata.get("timestamp") or metadata.get("release_timestamp")
        if isinstance(timestamp, (int, float)):
            try:
                return datetime.fromtimestamp(timestamp, UTC).replace(tzinfo=None)
            except (OSError, OverflowError, ValueError):
                return None
        upload_date = str(metadata.get("upload_date") or "").strip()
        if re.match(r"^\d{8}$", upload_date):
            try:
                return datetime(
                    int(upload_date[:4]),
                    int(upload_date[4:6]),
                    int(upload_date[6:8]),
                )
            except ValueError:
                return None
        return None

    @classmethod
    def _youtube_target_subtitle_lang_from_metadata(cls, metadata: dict[str, Any]) -> str:
        available = cls._youtube_available_subtitle_langs(metadata)
        original = cls._youtube_original_language(metadata, available)
        if original == "zh":
            return cls._first_available_subtitle_lang(available, _YOUTUBE_CHINESE_SUBTITLE_PRIORITY) or "zh-Hans"
        if original == "en":
            return cls._first_available_subtitle_lang(available, _YOUTUBE_ENGLISH_SUBTITLE_PRIORITY) or "en"
        return cls._first_available_subtitle_lang(available, _YOUTUBE_ENGLISH_SUBTITLE_PRIORITY) or _YOUTUBE_DEFAULT_SUBTITLE_LANG

    @classmethod
    def _youtube_available_subtitle_langs(cls, metadata: dict[str, Any]) -> set[str]:
        langs: set[str] = set()
        for key in ("subtitles", "automatic_captions"):
            value = metadata.get(key)
            if isinstance(value, dict):
                langs.update(str(lang).strip() for lang in value if str(lang).strip())
        return langs

    @classmethod
    def _youtube_original_language(cls, metadata: dict[str, Any], available: set[str]) -> str | None:
        for lang in available:
            if lang.endswith("-orig"):
                normalized = cls._normalize_youtube_language(lang.removesuffix("-orig"))
                if normalized in {"en", "zh"}:
                    return normalized
        metadata_lang = cls._normalize_youtube_language(str(metadata.get("language") or "").strip())
        return metadata_lang if metadata_lang in {"en", "zh"} else None

    @staticmethod
    def _normalize_youtube_language(lang: str) -> str | None:
        normalized = lang.strip().lower().replace("_", "-")
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("zh") or normalized in {"cmn", "yue"}:
            return "zh"
        return None

    @staticmethod
    def _first_available_subtitle_lang(available: set[str], candidates: tuple[str, ...]) -> str | None:
        return next((lang for lang in candidates if lang in available), None)

    @staticmethod
    def _youtube_subtitle_args(command: str, output: str, url: str, subtitle_lang: str) -> list[str]:
        return [
            command,
            "--ignore-no-formats-error",
            "--skip-download",
            "--newline",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            subtitle_lang,
            "--sub-format",
            "srt/vtt/best",
            "--output",
            output,
            url,
        ]

    @classmethod
    def _youtube_subtitle_command_display(cls, args: list[str]) -> str:
        if not args:
            return ""
        quoted_args = [shlex.quote(arg) for arg in args[:-1]]
        quoted_args.append(cls._double_quote_shell_arg(args[-1]))
        return " ".join(quoted_args)

    @staticmethod
    def _double_quote_shell_arg(value: str) -> str:
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"{escaped}"'

    def _subtitle_from_download_dir(self, directory: Path) -> dict[str, str] | None:
        files = sorted(directory.glob("subtitle.*"))
        subtitle_files = [item for item in files if item.suffix.lower() in {".vtt", ".srt"}]
        subtitle_file = self._preferred_subtitle_file(subtitle_files)
        if subtitle_file is None:
            return None
        return {
            "text": self._clean_subtitle_text(subtitle_file.read_text(encoding="utf-8", errors="replace")),
            "language": self._subtitle_language_from_path(subtitle_file),
            "format": subtitle_file.suffix.lstrip(".").lower(),
        }

    @classmethod
    def _preferred_subtitle_file(cls, files: list[Path]) -> Path | None:
        if not files:
            return None
        by_language = {cls._subtitle_language_from_path(item): item for item in files}
        for language in (*_YOUTUBE_ENGLISH_SUBTITLE_PRIORITY, *_YOUTUBE_CHINESE_SUBTITLE_PRIORITY):
            match = by_language.get(language)
            if match is not None:
                return match
        return files[0]

    @staticmethod
    def _subtitle_language_from_path(path: Path) -> str:
        parts = path.name.split(".")
        return parts[-2] if len(parts) >= 3 else "unknown"

    @staticmethod
    def _clean_subtitle_text(text: str) -> str:
        fragments: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            upper = line.upper()
            if (
                upper == "WEBVTT"
                or upper.startswith(("NOTE", "STYLE", "REGION"))
                or "-->" in line
                or line.isdigit()
                or re.match(r"^\d{1,2}:\d{2}:\d{2}[,.]\d{3}$", line)
            ):
                continue
            line = re.sub(r"^\s*-\s*", "", line)
            line = re.sub(r"<[^>]+>", "", line)
            line = re.sub(r"\{[^}]+\}", "", line)
            line = re.sub(r"\[[^\]]+\]", "", line)
            line = html.unescape(line).strip()
            if line:
                fragments.append(line)
        deduped: list[str] = []
        previous = ""
        for fragment in fragments:
            normalized = re.sub(r"\s+", " ", fragment).strip()
            if normalized and normalized != previous:
                deduped.append(normalized)
            previous = normalized
        joined = " ".join(deduped)
        joined = re.sub(r"\s+", " ", joined).strip()
        joined = re.sub(r"\s+([,.;:!?，。；：！？])", r"\1", joined)
        joined = re.sub(r"([([{（【])\s+", r"\1", joined)
        joined = re.sub(r"\s+([)\]}）】])", r"\1", joined)
        joined = re.sub(r"([。！？!?])\s+", r"\1\n", joined)
        joined = re.sub(r"(\.)(\s+)(?=[A-Z0-9])", ".\n", joined)
        return joined[:20000]

    @staticmethod
    def _is_candidate_link(source_type: str, href: str, title: str) -> bool:
        lowered = title.strip().lower()
        if len(lowered) < 8 or lowered in {"skip to content", "sign in", "sign up"}:
            return False
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("javascript:"):
            return False
        if source_type == "github":
            match = re.match(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?$", href.strip())
            if match is None:
                return False
            owner = match.group(1).lower()
            if owner in {"about", "collections", "customer-stories", "enterprise", "explore", "features", "github", "login", "marketplace", "new", "organizations", "pricing", "search", "security", "sponsors", "topics", "trending"}:
                return False
            return "/" in title or bool(re.search(r"[A-Za-z0-9_.-]+\s*/\s*[A-Za-z0-9_.-]+", title))
        if source_type == "youtube":
            return "/watch" in href and "v=" in href
        if source_type == "tradingview":
            parsed = urlparse(href.strip())
            path = parsed.path if parsed.scheme or parsed.netloc else href.strip()
            return re.match(r"^/script/[A-Za-z0-9]+[-/]", path) is not None
        return True

    @staticmethod
    def _child_text(node: ET.Element, child_name: str) -> str | None:
        child = node.find(child_name)
        if child is None or child.text is None:
            return None
        return child.text

    @staticmethod
    def _extract_feed_media_urls(node: ET.Element, html_text: str, base_url: str) -> list[str]:
        urls: list[str] = []
        for child in node.iter():
            tag = child.tag.lower()
            candidate = child.attrib.get("url") or child.attrib.get("href") or child.attrib.get("src")
            if candidate and (
                "enclosure" in tag
                or "thumbnail" in tag
                or "content" in tag
                or str(child.attrib.get("type") or "").startswith(("image/", "video/"))
            ):
                urls.append(urljoin(base_url, candidate))
        for value in re.findall(r"<(?:img|video|source)[^>]+(?:src|poster)=[\"']([^\"']+)[\"']", html_text, flags=re.IGNORECASE):
            urls.append(urljoin(base_url, value))
        for value in re.findall(r"https?://[^\s\"'<>]+", html_text):
            parsed = urlparse(value)
            if re.search(r"\.(?:jpg|jpeg|png|gif|webp|mp4|webm|mov)(?:$|[?#])", parsed.path, flags=re.IGNORECASE):
                urls.append(value)
        seen: set[str] = set()
        unique: list[str] = []
        for url in urls:
            clean = url.strip()
            if clean and clean not in seen:
                seen.add(clean)
                unique.append(clean)
        return unique[:12]

    @staticmethod
    def _clean_text(value: str) -> str:
        text = re.sub(r"<[^>]+>", " ", value)
        text = html.unescape(text)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _parse_published_at(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed

    def _recommend_action(self, evaluation: dict[str, Any], settings: StudioResearchSettings) -> str:
        try:
            score = float(evaluation.get("overallScore") or evaluation.get("overall_score") or 0)
        except (TypeError, ValueError):
            return "watch"
        if score < settings.thresholds.reject_below:
            return "reject"
        if score < settings.thresholds.watch_below:
            return "watch"
        if score < settings.thresholds.review_below:
            return "review"
        return "high_priority_review"

    def _build_workflow_payload(
        self,
        source: StudioResearchSourceSummary,
        evaluation: dict[str, Any],
        *,
        name: str | None,
        workflow_id: str,
    ) -> dict[str, Any]:
        source_doc = source.source if isinstance(source.source, dict) else {}
        description = str(source_doc.get("description") or source.title).strip()
        symbols = [str(item).strip().upper() for item in source.symbols_mentioned if str(item).strip()]
        timeframes = [str(item).strip() for item in source.timeframes_mentioned if str(item).strip()]
        primary_symbol = symbols[0] if symbols else "SPY"
        primary_timeframe = timeframes[0] if timeframes else "1d"
        base_name = (name or source.title or "Research Strategy Idea").strip()
        evaluation_id = str(evaluation.get("evaluationId") or "").strip() or None
        tags = [
            "research-generated",
            *[str(item).strip() for item in source_doc.get("tags", []) if str(item).strip()],
        ]
        metadata = {
            "researchSourceId": source.source_id,
            "researchEvaluationId": evaluation_id,
            "researchRecommendedAction": evaluation.get("recommendedAction"),
            "researchOverallScore": evaluation.get("overallScore"),
            "sourceType": source.source_type,
            "rightsStatus": source.rights_status,
        }
        risk_spec = build_minimal_risk_management_spec(
            workflow_id=workflow_id,
            strategy_id=workflow_id,
            symbols=symbols or [primary_symbol],
            asset_class="NON_OPTION",
        )
        ee_spec = build_percent_exit_engine_spec(
            workflow_id=workflow_id,
            strategy_id=workflow_id,
            symbols=symbols or [primary_symbol],
            timeframe=primary_timeframe,
            stop_loss_pct=0.005,
            take_profit_pct=0.01,
        ).model_dump(by_alias=True, mode="json")
        order_spec = build_default_order_spec()
        return {
                "workflowId": workflow_id,
                "name": base_name,
                "category": "research",
                "description": description,
                "tags": list(dict.fromkeys(tags)),
                "status": "draft",
                "executionProfile": {
                    "mode": "research",
                    "symbol": primary_symbol,
                    "timeframe": primary_timeframe,
                    "duration": "180d",
                    "timezone": "America/New_York",
                },
                "workflowConfig": {
                    "runtimeMode": "research",
                    "timezone": "America/New_York",
                    "liveTradingEnabled": False,
                },
                "universeSpec": {
                    "symbols": symbols or [primary_symbol],
                    "primaryTimeframe": primary_timeframe,
                    "currency": "USD",
                },
                "dataSubscriptionSpec": {
                    "subscriptions": [
                        {
                            "subscriptionId": f"bars:{primary_symbol}:{primary_timeframe}",
                            "symbol": primary_symbol,
                            "stream": "bars",
                            "timeframe": primary_timeframe,
                            "historyLookback": "180d",
                            "realtimeRequired": True,
                            "metadata": {"source": "research_generate_workflow"},
                        }
                    ]
                },
                "outputContract": {"type": "generic_object", "publishable": False},
                "runtimeSpecs": {
                    "riskSpec": risk_spec,
                    "eeSpec": ee_spec,
                    "orderSpec": order_spec,
                },
                "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
                "nodes": [
                    {
                        "nodeId": "market_bars",
                        "type": "source.market_bars",
                        "title": "Market Bars",
                        "description": description,
                        "config": {
                            "symbol": primary_symbol,
                            "timeframe": primary_timeframe,
                            "lookbackBars": 180,
                            "sourceId": source.source_id,
                            "evaluationId": evaluation_id,
                            "idea": description,
                        },
                    }
                ],
                "edges": [],
                "outputNodeId": "market_bars",
                "metadata": metadata,
        }

    @staticmethod
    def _slug(value: str) -> str:
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_")
        return normalized[:48] or "strategy_idea"
