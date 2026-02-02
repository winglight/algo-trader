"""Routes for reading News LLM request logs."""

from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Query

from .dependencies import NewsLlmLogStoreDependency
from .llm_logs import NewsLlmLogQuery, NewsLlmLogStore
from .schemas import NewsLlmLogEntryResponse, NewsLlmLogsResponse

router = APIRouter(prefix="/llm", tags=["News LLM"])


@router.get("/logs", response_model=NewsLlmLogsResponse)
def list_llm_logs(
    store: NewsLlmLogStore = NewsLlmLogStoreDependency,
    status: str | None = Query(None),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200, alias="page_size"),
) -> NewsLlmLogsResponse:
    if start and end and end < start:
        start, end = end, start
    query = NewsLlmLogQuery(
        page=page,
        page_size=page_size,
        status=status,
        start=start,
        end=end,
    )
    entries, total = store.fetch(query)
    items = [
        NewsLlmLogEntryResponse(
            id=entry.id,
            status=entry.status,
            created_at=entry.timestamp,
            model=entry.model,
            duration_ms=entry.duration_ms,
            prompt_id=entry.prompt_template_id,
            symbol=entry.symbols[0] if entry.symbols else None,
            symbols=entry.symbols,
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


__all__ = ["router"]
