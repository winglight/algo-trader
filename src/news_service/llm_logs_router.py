"""Routes for reading News LLM request logs."""

from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Query

from .dependencies import LlmLogStoreDependency
from .schemas import NewsLlmLogEntryResponse, NewsLlmLogsResponse
from .news_llm import NEWS_LLM_MODULE, NEWS_LLM_TRADE_GROUP
from src.llm import LlmLogStore

router = APIRouter(prefix="/llm", tags=["News LLM"])


@router.get("/logs", response_model=NewsLlmLogsResponse)
def list_llm_logs(
    store: LlmLogStore = LlmLogStoreDependency,
    status: str | None = Query(None),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200, alias="page_size"),
) -> NewsLlmLogsResponse:
    if start and end and end < start:
        start, end = end, start
    entries = store.fetch_recent(
        limit=500,
        module=NEWS_LLM_MODULE,
        group=NEWS_LLM_TRADE_GROUP,
    )
    filtered = _filter_entries(entries, status=status, start=start, end=end)
    total = len(filtered)
    page_value = max(page, 1)
    page_size_value = max(min(page_size, 200), 1)
    offset = (page_value - 1) * page_size_value
    entries = filtered[offset : offset + page_size_value]
    items = [
        NewsLlmLogEntryResponse(
            id=entry.id,
            status=entry.status,
            created_at=entry.timestamp,
            model=entry.model,
            duration_ms=entry.duration_ms,
            prompt_id=entry.template_id,
            symbol=None,
            symbols=[],
            request_id=entry.request_id,
            request=_format_payload(entry.request_payload),
            response=_format_payload(entry.response_payload),
            error=entry.error,
        )
        for entry in entries
    ]
    return NewsLlmLogsResponse(items=items, total=total)


def _format_payload(payload: object) -> str | None:
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    try:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    except TypeError:
        return str(payload)


def _filter_entries(entries, *, status: str | None, start: datetime | None, end: datetime | None):
    normalized_status = status.strip().lower() if status else None
    normalized_start = start
    normalized_end = end
    if normalized_start and normalized_end and normalized_end < normalized_start:
        normalized_start, normalized_end = normalized_end, normalized_start
    filtered = []
    for entry in entries:
        if normalized_status and normalized_status not in entry.status.lower():
            continue
        if normalized_start and entry.timestamp < normalized_start:
            continue
        if normalized_end and entry.timestamp > normalized_end:
            continue
        filtered.append(entry)
    return filtered


__all__ = ["router"]
