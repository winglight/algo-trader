"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from .dependencies import (
    NewsLlmConfigStoreDependency,
    NewsLlmLogStoreDependency,
    NewsLlmPayloadBuilderDependency,
    RepositoryDependency,
    TradeSignalRepositoryDependency,
)
from .news_llm import (
    NewsLlmConfigResponse,
    NewsLlmConfigStore,
    NewsLlmConfigUpdateRequest,
    NewsLlmPayloadBuilder,
    NewsLlmPromptTestRequest,
    NewsLlmPromptTestResult,
)
from .news_llm_workflow import generate_news_llm_signals
from .schemas import (
    NewsLlmSignalRequest,
    NewsLlmSignalResponse,
    NewsLlmTradeSignalEntry,
    NewsLlmTradeSignalsResponse,
)
from .trade_signal_repository import NewsTradeSignalRepository

router = APIRouter(prefix="/news-llm", tags=["News LLM"])
LOGGER = logging.getLogger(__name__)


@router.get("/config", response_model=NewsLlmConfigResponse)
def get_llm_config(
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
) -> NewsLlmConfigResponse:
    config = store.get_config()
    return NewsLlmConfigResponse(config=config, updated_at=store.updated_at)


@router.put("/config", response_model=NewsLlmConfigResponse)
def update_llm_config(
    request: NewsLlmConfigUpdateRequest,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
) -> NewsLlmConfigResponse:
    return store.save_config(request.config)


@router.post("/generate", response_model=NewsLlmSignalResponse)
async def generate_signals(
    request: NewsLlmSignalRequest,
    http_request: Request,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
    log_store=NewsLlmLogStoreDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmSignalResponse:
    config = store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = next((entry for entry in config.prompts if entry.id == prompt_id), None)
    if prompt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Prompt template not found",
        )

    symbol = (request.symbol or "").strip().upper()
    if not symbol:
        for entry in config.symbols:
            if entry.enabled and entry.symbol:
                symbol = entry.symbol.upper()
                break
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Symbol is required to generate signals",
        )

    if not config.llm.url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="LLM URL is not configured",
        )

    redis_manager = getattr(http_request.app.state, "redis_manager", None)
    settings = getattr(http_request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    signals, message = await generate_news_llm_signals(
        config=config,
        prompt=prompt,
        prompt_id=prompt_id,
        symbol=symbol,
        builder=builder,
        repository=repository,
        log_store=log_store,
        trade_signal_repository=trade_signal_repository,
        redis_manager=redis_manager,
        redis_channel=channel,
        max_news_items=request.max_news_items,
        sample=request.sample,
    )
    return NewsLlmSignalResponse(
        ok=bool(signals),
        message=message,
        prompt_id=prompt_id,
        symbol=symbol,
        signals=signals,
    )


@router.post("/prompts/test", response_model=NewsLlmPromptTestResult)
async def test_prompt(
    request: NewsLlmPromptTestRequest,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
) -> NewsLlmPromptTestResult:
    config = store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = next((entry for entry in config.prompts if entry.id == prompt_id), None)
    if prompt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Prompt template not found",
        )

    symbol = None
    for entry in config.symbols:
        if entry.enabled and entry.symbol:
            symbol = entry.symbol.upper()
            break

    news_items = repository.list_news(symbol=symbol, limit=10)
    payload = await builder.build_payload(
        template=prompt,
        symbol=symbol,
        news_items=news_items,
        market_data_override=config.market_data,
        position_data=config.position_data,
        sample=request.sample,
    )

    message = "Prompt payload assembled."
    response_snippet = payload.prompt[:500] if payload.prompt else None
    return NewsLlmPromptTestResult(ok=True, message=message, response_snippet=response_snippet)


@router.get("/signals", response_model=NewsLlmTradeSignalsResponse)
async def list_trade_signals(
    status_filter: str | None = Query(default=None, alias="status"),
    execution_status: str | None = None,
    symbol: str | None = None,
    page: int = 1,
    page_size: int = 20,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmTradeSignalsResponse:
    if trade_signal_repository is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Trade signal database is not configured",
        )

    normalized_symbol = symbol.strip().upper() if symbol else None
    normalized_status = status_filter.strip().lower() if status_filter else None
    normalized_execution = execution_status.strip().lower() if execution_status else None

    page_value = max(1, page)
    page_size_value = min(max(1, page_size), 200)
    offset = (page_value - 1) * page_size_value

    records = await trade_signal_repository.list_signals(
        symbol=normalized_symbol,
        execution_status=normalized_execution,
        status=normalized_status,
        limit=page_size_value,
        offset=offset,
    )
    total = await trade_signal_repository.count_signals(
        symbol=normalized_symbol,
        execution_status=normalized_execution,
        status=normalized_status,
    )

    items = [
        NewsLlmTradeSignalEntry(
            id=record.signal_id,
            symbol=record.symbol,
            rating=_action_to_rating(record.action),
            confidence=float(record.confidence or 0.0),
            status=_resolve_trade_signal_status(record.execution_status),
            created_at=record.created_at,
            strategy=record.news_ref,
            order_id=str(record.execution_order_id) if record.execution_order_id else None,
            execution_status=record.execution_status,
            execution_message=record.execution_reason,
        )
        for record in records
    ]
    return NewsLlmTradeSignalsResponse(items=items, total=total)


def _resolve_trade_signal_status(execution_status: str | None) -> str:
    if execution_status:
        return "executed"
    return "new"


def _action_to_rating(action: str | None) -> float:
    if not action:
        return 0.0
    normalized = action.strip().lower()
    if normalized in {"buy", "long"}:
        return 1.0
    if normalized in {"sell", "short"}:
        return -1.0
    return 0.0


__all__ = ["router"]
