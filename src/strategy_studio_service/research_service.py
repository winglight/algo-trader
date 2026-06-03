"""Use cases for Strategy Studio research automation."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from src.llm import LlmService

from .research_repository import StudioResearchRepository
from .research_schemas import (
    StudioResearchActionRequest,
    StudioResearchManualSourceRequest,
    StudioResearchSettings,
    StudioResearchSourceSummary,
)


class StudioResearchService:
    def __init__(
        self,
        repository: StudioResearchRepository,
        *,
        llm_service: LlmService | None = None,
        tenant_id: str = "public-cloud",
        workspace_id: str = "guest-default-workspace",
    ) -> None:
        self._repository = repository
        self._llm_service = llm_service
        self._tenant_id = tenant_id
        self._workspace_id = workspace_id

    async def get_settings(self) -> tuple[StudioResearchSettings, str | None]:
        return await self._repository.load_settings(
            tenant_id=self._tenant_id,
            workspace_id=self._workspace_id,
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
            workspace_id=self._workspace_id,
            updated_by=updated_by,
        )

    async def create_manual_source(self, payload: StudioResearchManualSourceRequest) -> StudioResearchSourceSummary:
        settings, _ = await self.get_settings()
        content_hash = self._hash_manual_source(payload)
        duplicate = await self._repository.find_source_by_hash(content_hash)
        source_id = f"src_{uuid4().hex[:16]}"
        description = payload.description.strip()
        title = (payload.title or "").strip() or description[:80] or "Manual Strategy Idea"
        status = "summary_pending" if settings.manual_entry_auto_evaluate and settings.llm.enabled else "collected"
        source_payload = {
            "source_id": source_id,
            "tenant_id": self._tenant_id,
            "workspace_id": self._workspace_id,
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
                "tags": payload.tags,
                "note": payload.note,
                "manual": True,
            },
        }
        source = await self._repository.create_source(source_payload)
        if settings.manual_entry_auto_evaluate and settings.llm.enabled and not source.get("duplicateOfSourceId"):
            try:
                await self.evaluate_source(source_id)
                refreshed = await self._repository.get_source(source_id)
                if refreshed is not None:
                    source = refreshed
            except Exception:
                await self._repository.update_source_status(source_id, "llm_request_failed")
                refreshed = await self._repository.get_source(source_id)
                if refreshed is not None:
                    source = refreshed
        return await self._source_summary(source)

    async def list_sources(
        self,
        *,
        status: str | None,
        source_type: str | None,
        query: str | None,
        page: int,
        page_size: int,
    ) -> tuple[list[StudioResearchSourceSummary], int]:
        items, total = await self._repository.list_sources(
            status=status,
            source_type=source_type,
            query=query,
            page=page,
            page_size=page_size,
        )
        return [await self._source_summary(item) for item in items], total

    async def get_source(self, source_id: str) -> StudioResearchSourceSummary:
        source = await self._repository.get_source(source_id)
        if source is None:
            raise KeyError(source_id)
        return await self._source_summary(source)

    async def apply_action(
        self,
        source_id: str,
        payload: StudioResearchActionRequest,
        *,
        user_id: str = "guest",
    ) -> tuple[dict[str, Any], StudioResearchSourceSummary]:
        if await self._repository.get_source(source_id) is None:
            raise KeyError(source_id)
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
            linked_preset_id=payload.linked_preset_id,
            linked_strategy_id=payload.linked_strategy_id,
            metadata=metadata,
        )
        return action, await self.get_source(source_id)

    async def evaluate_source(self, source_id: str) -> dict[str, Any]:
        source = await self._repository.get_source(source_id)
        if source is None:
            raise KeyError(source_id)
        settings, _ = await self.get_settings()
        if not settings.llm.enabled:
            await self._repository.update_source_status(source_id, "llm_disabled")
            raise RuntimeError("Research LLM evaluation is disabled")
        if self._llm_service is None:
            await self._repository.update_source_status(source_id, "llm_not_configured")
            raise RuntimeError("LLM service is not configured")
        result = await self._llm_service.run(
            module="strategy_research_evaluation",
            template_id=settings.llm.evaluation_template_id,
            variables={
                "source": source,
                "thresholds": settings.thresholds.model_dump(by_alias=True),
            },
            request_id=source_id,
        )
        if not result.ok:
            await self._repository.update_source_status(source_id, "llm_request_failed")
            raise RuntimeError(result.error or "LLM request failed")
        if not isinstance(result.json_payload, dict):
            await self._repository.update_source_status(source_id, "llm_parse_failed")
            raise RuntimeError("LLM response did not contain a JSON object")
        evaluation = dict(result.json_payload)
        evaluation.setdefault("sourceId", source_id)
        evaluation.setdefault("recommendedAction", self._recommend_action(evaluation, settings))
        return await self._repository.save_evaluation(
            evaluation_id=f"eval_{uuid4().hex[:16]}",
            source_id=source_id,
            evaluation=evaluation,
            llm_log_id=result.log_id,
        )

    async def _source_summary(self, source: dict[str, Any]) -> StudioResearchSourceSummary:
        payload = dict(source)
        payload["latestEvaluation"] = await self._repository.latest_evaluation(str(source["sourceId"]))
        payload["latestAction"] = await self._repository.latest_action(str(source["sourceId"]))
        return StudioResearchSourceSummary.model_validate(payload)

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
