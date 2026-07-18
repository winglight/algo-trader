"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

import logging
import csv
import json
import httpx
from io import StringIO
from datetime import UTC, datetime
from typing import Any, Mapping
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from .dependencies import (
    LlmProviderConfigStoreDependency,
    LlmPromptTemplateStoreDependency,
    LlmServiceDependency,
    NewsBusinessConfigStoreDependency,
    NewsLlmRunStoreDependency,
    NewsLlmConfigStoreDependency,
    NewsLlmPayloadBuilderDependency,
    RepositoryDependency,
    TradeSignalRepositoryDependency,
)
from .news_llm import (
    NEWS_LLM_MODULE,
    NEWS_LLM_SENTIMENT_GROUP,
    NEWS_LLM_TRADE_GROUP,
    NewsLlmConfig,
    NewsLlmConfigResponse,
    NewsLlmConfigStore,
    NewsLlmConfigUpdateRequest,
    NewsLlmConnectionConfig,
    NewsLlmPayloadBuilder,
    NewsLlmPromptTestRequest,
    NewsLlmPromptTestResult,
    NewsLlmPromptTemplate,
    NewsLlmRuntimeSnapshot,
)
from .news_llm_runs import NewsLlmRunStore
from .news_config import NewsBusinessConfigStore, next_non_weekend_schedule_time
from .news_llm_workflow import (
    generate_news_llm_signals,
    parse_news_llm_signals_from_result,
    persist_news_trade_signals,
    publish_news_trade_signals,
    run_news_llm_request,
)
from .schemas import (
    NewsLlmSignalEntry,
    NewsLlmRunResponse,
    NewsLlmRunsResponse,
    NewsLlmSignalRequest,
    NewsLlmSignalResponse,
    NewsLlmTradeSignalEntry,
    NewsLlmTradeSignalsResponse,
)
from .trade_signal_repository import NewsTradeSignalRepository
from ati_shared_sdk.llm import LlmPromptTemplate, LlmPromptTemplateStore, LlmProviderConfig, LlmProviderConfigStore, LlmService

router = APIRouter(prefix="/news-llm", tags=["News LLM"])
LOGGER = logging.getLogger(__name__)
DEFAULT_NEWS_TRADE_PROMPT_ID = "news-llm-trade-default"
DEFAULT_NEWS_SENTIMENT_PROMPT_ID = "news-sentiment-default"


class NewsLlmPromptTemplatesPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    templates: list[NewsLlmPromptTemplate]
    updated_at: str | None = None


@router.get("/config", response_model=NewsLlmConfigResponse)
def get_llm_config(
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmConfigResponse:
    _ensure_default_templates(llm_template_store)
    config = store.get_config()
    return NewsLlmConfigResponse(
        config=_build_response_config(config, llm_config_store, llm_template_store),
        updated_at=store.updated_at,
    )


@router.put("/config", response_model=NewsLlmConfigResponse)
async def update_llm_config(
    request: NewsLlmConfigUpdateRequest,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmConfigResponse:
    _ensure_default_templates(llm_template_store)
    await _save_llm_provider_config(request.config, llm_config_store)
    await _save_llm_prompt_templates(request.config, llm_template_store)
    sanitized = store.save_config(_sanitize_news_llm_config(request.config))
    return NewsLlmConfigResponse(
        config=_build_response_config(sanitized.config, llm_config_store, llm_template_store),
        updated_at=sanitized.updated_at,
    )


@router.post("/generate", response_model=NewsLlmSignalResponse)
async def generate_signals(
    request: NewsLlmSignalRequest,
    http_request: Request,
    news_config_store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
) -> NewsLlmSignalResponse:
    _ensure_default_templates(llm_template_store)
    config = news_config_store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = _resolve_prompt_template(llm_template_store, prompt_id)
    prompts = getattr(config, "prompts", None)
    if prompt is None and prompts:
        await _save_llm_prompt_templates(config, llm_template_store)
        prompt = _resolve_prompt_template(llm_template_store, prompt_id)
    if prompt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Prompt template not found",
        )

    symbol = (request.symbol or "").strip().upper()
    if not symbol:
        for entry in config.subscriptions:
            if entry.enabled and entry.symbol:
                symbol = entry.symbol.upper()
                break
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Symbol is required to generate signals",
        )

    if not llm_config_store.get_config().url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="LLM URL is not configured",
        )

    redis_manager = getattr(http_request.app.state, "redis_manager", None)
    settings = getattr(http_request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    workflow = await generate_news_llm_signals(
        app=http_request.app,
        config=config,
        prompt=prompt,
        prompt_id=prompt_id,
        symbol=symbol,
        builder=builder,
        repository=repository,
        llm_service=llm_service,
        trade_signal_repository=trade_signal_repository,
        redis_manager=redis_manager,
        redis_channel=channel,
        max_news_items=request.max_news_items,
        sample=request.sample,
    )
    _record_trade_run(
        run_store,
        trigger="api_generate",
        symbol=symbol,
        prompt_id=prompt_id,
        llm_log_id=workflow.llm_log_id,
        request_payload={
            "symbol": symbol,
            "max_news_items": request.max_news_items,
            "sample": request.sample,
            "llm_request_payload": workflow.llm_request or {},
        },
        response_payload={
            "parsed": workflow.llm_response,
            "llm_response_payload": workflow.llm_response_payload or {},
        },
        signals=workflow.signals,
        message=workflow.message,
        strategy_dispatch_payloads=workflow.strategy_dispatch_payloads,
    )
    return NewsLlmSignalResponse(
        ok=bool(workflow.signals),
        message=workflow.message,
        prompt_id=prompt_id,
        symbol=symbol,
        signals=workflow.signals,
    )


@router.post("/prompts/test", response_model=NewsLlmPromptTestResult)
async def test_prompt(
    http_request: Request,
    request: NewsLlmPromptTestRequest,
    news_config_store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
) -> NewsLlmPromptTestResult:
    _ensure_default_templates(llm_template_store)
    config = news_config_store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = _resolve_prompt_template(llm_template_store, prompt_id)
    if prompt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Prompt template not found",
        )

    symbol = (request.symbol or "").strip().upper() or None
    if symbol is None:
        for entry in config.subscriptions:
            if entry.enabled and entry.symbol:
                symbol = entry.symbol.upper()
                break

    try:
        news_items = repository.list_news(symbol=symbol, limit=request.max_news_items)
        market_data_override = request.market_data if isinstance(request.market_data, dict) else config.market_data
        position_data_override = (
            request.position_data if isinstance(request.position_data, dict) else config.position_data
        )
        payload = await builder.build_payload(
            template=prompt,
            symbol=symbol,
            news_items=news_items,
            market_data_override=market_data_override,
            position_data=position_data_override,
            sample=request.sample,
        )
        attachments = _build_preview_attachments(payload.context)
        if not request.run_llm:
            rendered = payload.prompt or ""
            snippet = rendered[:2000] if rendered else None
            return NewsLlmPromptTestResult(
                ok=True,
                message="Prompt payload assembled.",
                response_snippet=snippet,
                rendered_prompt=rendered,
                payload_context=payload.context,
                attachments=attachments,
                llm_response=None,
                llm_log_id=None,
            )
        if not llm_config_store.get_config().url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="LLM URL is not configured",
            )
        result = await run_news_llm_request(
            app=http_request.app,
            llm_service=llm_service,
            template_id=prompt.id,
            variables=payload.context,
            source="news_llm.prompt_test",
            symbol=symbol,
        )
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("News LLM prompt test failed")
        return NewsLlmPromptTestResult(
            ok=False,
            message=f"Prompt test failed: {exc}",
            response_snippet=None,
            rendered_prompt=None,
            payload_context={},
            attachments={},
            llm_response=None,
            llm_log_id=None,
        )
    response_payload, signals, invalid_count = parse_news_llm_signals_from_result(result, symbol or "")
    redis_manager = getattr(http_request.app.state, "redis_manager", None)
    settings = getattr(http_request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    if result.ok and signals:
        await persist_news_trade_signals(
            signals,
            prompt_id=prompt.id,
            repository=trade_signal_repository,
        )
        strategy_dispatch_payloads = await publish_news_trade_signals(
            signals,
            redis_manager=redis_manager,
            channel=channel,
            prompt_id=prompt.id,
            symbol=symbol,
        )
    else:
        strategy_dispatch_payloads = []
    _record_trade_run(
        run_store,
        trigger="manual_test",
        symbol=symbol,
        prompt_id=prompt.id,
        llm_log_id=result.log_id,
        request_payload={
            "symbol": symbol,
            "max_news_items": request.max_news_items,
            "sample": request.sample,
        },
        response_payload=response_payload,
        signals=signals,
        message="LLM test executed successfully." if result.ok else (result.error or "LLM test failed."),
        invalid_count=invalid_count,
        strategy_dispatch_payloads=strategy_dispatch_payloads,
    )
    response_text = _stringify_payload(response_payload)
    snippet = response_text[:2000] if response_text else None
    return NewsLlmPromptTestResult(
        ok=result.ok,
        message="LLM test executed successfully." if result.ok else (result.error or "LLM test failed."),
        response_snippet=snippet,
        rendered_prompt=payload.prompt,
        payload_context=payload.context,
        attachments=attachments,
        llm_response=response_payload,
        llm_log_id=result.log_id,
    )


@router.get("/runtime-snapshot", response_model=NewsLlmRuntimeSnapshot)
async def get_runtime_snapshot(
    http_request: Request,
    symbol: str | None = Query(default=None),
    news_config_store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
) -> NewsLlmRuntimeSnapshot:
    config = news_config_store.get_config()
    resolved_symbol = (symbol or "").strip().upper() or None
    if resolved_symbol is None:
        for entry in config.subscriptions:
            if entry.enabled and entry.symbol:
                resolved_symbol = entry.symbol.strip().upper()
                break
    market_data = config.market_data
    if resolved_symbol:
        try:
            payload = await builder.build_payload(
                template=NewsLlmPromptTemplate(id="runtime", name="runtime", template="{{symbol}}"),
                symbol=resolved_symbol,
                news_items=[],
                market_data_override=None,
                position_data=None,
                sample=None,
            )
            market_block = payload.context.get("market_data")
            if isinstance(market_block, dict):
                market_data = market_block
        except Exception:
            LOGGER.exception("Failed to build market data runtime snapshot")
    position_data = await _fetch_account_positions(http_request=http_request, fallback=config.position_data)
    return NewsLlmRuntimeSnapshot(
        symbol=resolved_symbol,
        market_data=market_data if isinstance(market_data, dict) else None,
        position_data=position_data if isinstance(position_data, dict) else None,
        updated_at=datetime.now(UTC).isoformat(),
    )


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


@router.get("/runs", response_model=NewsLlmRunsResponse)
async def list_runs(
    limit: int = Query(default=30, ge=1, le=200),
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
    news_config_store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmRunsResponse:
    runs = run_store.list_recent(limit=limit)
    items = await _build_run_responses(runs, trade_signal_repository)
    config = news_config_store.get_config()
    now = datetime.now(UTC)
    next_runs: dict[str, str] = {}
    for subscription in config.subscriptions:
        if not subscription.enabled:
            continue
        try:
            next_runs[subscription.symbol.upper()] = next_non_weekend_schedule_time(
                after=now,
                interval_minutes=subscription.interval_minutes,
                cron=subscription.cron,
            ).isoformat()
        except Exception:
            continue
    return NewsLlmRunsResponse(
        items=items,
        total=len(items),
        subscribed_symbols=[entry.symbol.upper() for entry in config.subscriptions if entry.enabled],
        next_runs=next_runs,
    )


@router.post("/runs/{run_id}/retry-llm", response_model=NewsLlmRunResponse)
async def retry_run_llm(
    run_id: str,
    http_request: Request,
    news_config_store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
) -> NewsLlmRunResponse:
    existing = run_store.get_run(run_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    symbol = str(existing.get("symbol") or "").strip().upper() or None
    config = news_config_store.get_config()
    prompt_id = str(existing.get("prompt_id") or "").strip() or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Prompt template is not configured")
    prompt = _resolve_prompt_template(llm_template_store, prompt_id)
    if prompt is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Prompt template not found")
    news_items = repository.list_news(symbol=symbol, limit=20)
    if not news_items:
        total_cached_count = None
        iter_news = getattr(repository, "iter_news", None)
        if callable(iter_news):
            try:
                total_cached_count = len(iter_news())
            except Exception:
                total_cached_count = None
        if total_cached_count and total_cached_count > 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"No recent news available for {symbol or 'current symbol'} within the retention window. "
                    "Cached news exists but is older than the current news retention period."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No recent news available for {symbol or 'current symbol'}. Refresh ingestion sources first.",
        )
    payload = await builder.build_payload(
        template=prompt,
        symbol=symbol,
        news_items=news_items,
        market_data_override=config.market_data,
        position_data=config.position_data,
        prefer_latest_market_data=True,
        sample=None,
    )
    result = await run_news_llm_request(
        app=http_request.app,
        llm_service=llm_service,
        template_id=prompt.id,
        variables=payload.context,
        source="news_llm.retry_run",
        symbol=symbol,
        metadata={"source_run_id": run_id},
    )
    response_payload, signals, invalid_count = parse_news_llm_signals_from_result(result, symbol or "")
    redis_manager = getattr(http_request.app.state, "redis_manager", None)
    settings = getattr(http_request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    if result.ok and signals:
        await persist_news_trade_signals(signals, prompt_id=prompt.id, repository=trade_signal_repository)
        strategy_dispatch_payloads = await publish_news_trade_signals(
            signals,
            redis_manager=redis_manager,
            channel=channel,
            prompt_id=prompt.id,
            symbol=symbol,
        )
    else:
        strategy_dispatch_payloads = []
    run = _record_trade_run(
        run_store,
        trigger="retry_llm",
        symbol=symbol,
        prompt_id=prompt.id,
        llm_log_id=result.log_id,
        request_payload={
            "symbol": symbol,
            "source_run_id": run_id,
            "llm_request_payload": result.request_payload if isinstance(result.request_payload, Mapping) else {},
        },
        response_payload={
            "parsed": response_payload,
            "llm_response_payload": result.response_payload,
        },
        signals=signals,
        message="Retry completed." if result.ok else (result.error or "Retry failed."),
        invalid_count=invalid_count,
        parent_run_id=run_id,
        strategy_dispatch_payloads=strategy_dispatch_payloads,
    )
    items = await _build_run_responses([run], trade_signal_repository)
    return items[0]


@router.post("/runs/{run_id}/regenerate-signals", response_model=NewsLlmRunResponse)
async def regenerate_run_signals(
    run_id: str,
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmRunResponse:
    existing = run_store.get_run(run_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    symbol = str(existing.get("symbol") or "").strip().upper()
    response_payload = existing.get("response_payload")
    parsed_source = response_payload.get("parsed") if isinstance(response_payload, Mapping) else response_payload
    parsed_payload = type("Result", (), {"json_payload": parsed_source, "text": None})()
    _, signals, invalid_count = parse_news_llm_signals_from_result(parsed_payload, symbol)
    prompt_id = str(existing.get("prompt_id") or "").strip() or None
    if signals:
        await persist_news_trade_signals(signals, prompt_id=prompt_id, repository=trade_signal_repository)
    run = _record_trade_run(
        run_store,
        trigger="regenerate_signals",
        symbol=symbol or None,
        prompt_id=prompt_id,
        llm_log_id=str(existing.get("llm_log_id") or "").strip() or None,
        request_payload={"source_run_id": run_id},
        response_payload=response_payload,
        signals=signals,
        message="Signals regenerated from stored AI response.",
        invalid_count=invalid_count,
        parent_run_id=run_id,
    )
    items = await _build_run_responses([run], trade_signal_repository)
    return items[0]


@router.post("/runs/{run_id}/resend-strategy", response_model=NewsLlmRunResponse)
async def resend_run_to_strategy(
    run_id: str,
    http_request: Request,
    run_store: NewsLlmRunStore = NewsLlmRunStoreDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmRunResponse:
    existing = run_store.get_run(run_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    raw_signals = existing.get("signals")
    if not isinstance(raw_signals, list):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Run does not contain signals")
    signals: list[NewsLlmSignalEntry] = []
    for item in raw_signals:
        if not isinstance(item, Mapping):
            continue
        signals.append(NewsLlmSignalEntry.model_validate(item))
    redis_manager = getattr(http_request.app.state, "redis_manager", None)
    settings = getattr(http_request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    strategy_dispatch_payloads = await publish_news_trade_signals(
        signals,
        redis_manager=redis_manager,
        channel=channel,
        prompt_id=str(existing.get("prompt_id") or "").strip() or None,
        symbol=str(existing.get("symbol") or "").strip() or None,
    )
    run = _record_trade_run(
        run_store,
        trigger="resend_strategy",
        symbol=str(existing.get("symbol") or "").strip() or None,
        prompt_id=str(existing.get("prompt_id") or "").strip() or None,
        llm_log_id=str(existing.get("llm_log_id") or "").strip() or None,
        request_payload={"source_run_id": run_id},
        response_payload=existing.get("response_payload"),
        signals=signals,
        message="Signals republished to strategy channel.",
        parent_run_id=run_id,
        strategy_dispatch_payloads=strategy_dispatch_payloads,
    )
    items = await _build_run_responses([run], trade_signal_repository)
    return items[0]


@router.get("/templates", response_model=NewsLlmPromptTemplatesPayload)
def list_prompt_templates(
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmPromptTemplatesPayload:
    _ensure_default_templates(llm_template_store)
    templates = [
        _to_news_prompt_template(entry)
        for entry in llm_template_store.list_templates()
        if _is_news_trade_template(entry)
    ]
    return NewsLlmPromptTemplatesPayload(templates=templates, updated_at=llm_template_store.updated_at)


@router.put("/templates", response_model=NewsLlmPromptTemplatesPayload)
async def replace_prompt_templates(
    payload: NewsLlmPromptTemplatesPayload,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmPromptTemplatesPayload:
    _ensure_default_templates(llm_template_store)
    other_templates = [
        item for item in llm_template_store.list_templates() if not _is_news_trade_template(item)
    ]
    now = datetime.now(UTC).isoformat()
    news_templates = [
        LlmPromptTemplate(
            id=item.id,
            module=NEWS_LLM_MODULE,
            group=item.group or NEWS_LLM_TRADE_GROUP,
            name=item.name,
            template=item.template,
            description=None,
            output_schema_hint=None,
            enabled=True,
            updated_at=item.updated_at or now,
        )
        for item in payload.templates
    ]
    saved, updated_at = await llm_template_store.save_templates([*other_templates, *news_templates])
    templates = [
        _to_news_prompt_template(entry)
        for entry in saved
        if _is_news_trade_template(entry)
    ]
    return NewsLlmPromptTemplatesPayload(templates=templates, updated_at=updated_at)


@router.delete("/templates/{template_id}", response_model=NewsLlmPromptTemplatesPayload)
async def delete_prompt_template(
    template_id: str,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmPromptTemplatesPayload:
    _ensure_default_templates(llm_template_store)
    target = template_id.strip()
    if not target:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="template_id is required")
    retained = [
        item
        for item in llm_template_store.list_templates()
        if not (_is_news_trade_template(item) and item.id == target)
    ]
    saved, updated_at = await llm_template_store.save_templates(retained)
    templates = [
        _to_news_prompt_template(entry)
        for entry in saved
        if _is_news_trade_template(entry)
    ]
    return NewsLlmPromptTemplatesPayload(templates=templates, updated_at=updated_at)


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


def _build_response_config(
    config: NewsLlmConfig,
    llm_config_store: LlmProviderConfigStore,
    llm_template_store: LlmPromptTemplateStore,
) -> NewsLlmConfig:
    _ensure_default_templates(llm_template_store)
    llm_config = llm_config_store.get_config()
    prompt_templates = [
        _to_news_prompt_template(template)
        for template in llm_template_store.list_templates()
        if _is_news_trade_template(template)
    ]
    if not prompt_templates and config.prompts:
        prompt_templates = list(config.prompts)
    active_prompt_id = config.active_prompt_id
    if active_prompt_id and not any(entry.id == active_prompt_id for entry in prompt_templates):
        active_prompt_id = None
    if not active_prompt_id and prompt_templates:
        active_prompt_id = prompt_templates[0].id
    return config.model_copy(
        update={
            "llm": NewsLlmConnectionConfig(
                url=llm_config.url,
                token=llm_config.token,
                model=llm_config.model,
                timeout_seconds=llm_config.timeout_seconds,
            ),
            "prompts": prompt_templates,
            "active_prompt_id": active_prompt_id,
        }
    )


async def _save_llm_provider_config(
    config: NewsLlmConfig,
    llm_config_store: LlmProviderConfigStore,
) -> None:
    llm_payload = config.llm
    llm_config = LlmProviderConfig(
        url=llm_payload.url,
        token=llm_payload.token,
        model=llm_payload.model or "gpt-4o-mini",
        timeout_seconds=llm_payload.timeout_seconds or 30,
        is_new_session=True,
    )
    await llm_config_store.save_config(llm_config)


async def _save_llm_prompt_templates(
    config: NewsLlmConfig,
    llm_template_store: LlmPromptTemplateStore,
) -> None:
    other_templates = [
        item for item in llm_template_store.list_templates() if not _is_news_trade_template(item)
    ]
    news_templates = [
        LlmPromptTemplate(
            id=entry.id,
            module=NEWS_LLM_MODULE,
            group=entry.group or NEWS_LLM_TRADE_GROUP,
            name=entry.name,
            template=entry.template,
            description=None,
            output_schema_hint=None,
            enabled=True,
            updated_at=entry.updated_at,
        )
        for entry in config.prompts
    ]
    await llm_template_store.save_templates([*other_templates, *news_templates])


def _sanitize_news_llm_config(config: NewsLlmConfig) -> NewsLlmConfig:
    return config.model_copy(
        update={
            "llm": NewsLlmConnectionConfig(),
            "prompts": [],
        }
    )


def _resolve_prompt_template(
    llm_template_store: LlmPromptTemplateStore,
    prompt_id: str,
) -> NewsLlmPromptTemplate | None:
    prompt = llm_template_store.find_template(NEWS_LLM_MODULE, prompt_id)
    if prompt is None:
        return None
    return _to_news_prompt_template(prompt)


def _to_news_prompt_template(template: LlmPromptTemplate) -> NewsLlmPromptTemplate:
    return NewsLlmPromptTemplate(
        id=template.id,
        group=template.group or NEWS_LLM_TRADE_GROUP,
        name=template.name,
        template=template.template,
        updated_at=template.updated_at,
    )


def _is_news_trade_template(template: LlmPromptTemplate) -> bool:
    return (
        template.module == NEWS_LLM_MODULE
        and (template.group or "default").strip().lower() == NEWS_LLM_TRADE_GROUP
    )


def _build_preview_attachments(context: dict[str, object]) -> dict[str, str]:
    attachments: dict[str, str] = {}
    news = context.get("news")
    if isinstance(news, list):
        news_rows = [entry for entry in news if isinstance(entry, dict)]
        if news_rows:
            attachments["news.csv"] = _to_csv(
                news_rows,
                ["id", "title", "published_at", "symbol", "content"],
            )
    market_data = context.get("market_data")
    if isinstance(market_data, dict):
        bars = market_data.get("bars")
        if isinstance(bars, list):
            bar_rows = [entry for entry in bars if isinstance(entry, dict)]
            if bar_rows:
                attachments["market_data.csv"] = _to_csv(
                    bar_rows,
                    ["timestamp", "open", "high", "low", "close", "volume"],
                )
    position_data = context.get("position_data")
    if isinstance(position_data, dict):
        positions = position_data.get("positions")
        if isinstance(positions, list):
            filtered = []
            for entry in positions:
                if not isinstance(entry, dict):
                    continue
                filtered.append(
                    {
                        "symbol": entry.get("symbol"),
                        "local_symbol": entry.get("local_symbol") or entry.get("localSymbol"),
                        "position": entry.get("position"),
                        "avg_cost": entry.get("avg_cost"),
                    }
                )
            attachments["positions.csv"] = _to_csv(
                filtered,
                ["symbol", "local_symbol", "position", "avg_cost"],
            )
    return attachments


def _to_csv(rows: list[dict[str, object]], fieldnames: list[str]) -> str:
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        record: dict[str, str] = {}
        for field in fieldnames:
            value = row.get(field)
            if isinstance(value, list):
                record[field] = ",".join(str(item) for item in value)
            elif value is None:
                record[field] = ""
            else:
                record[field] = str(value)
        writer.writerow(record)
    return output.getvalue()


def _stringify_payload(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except TypeError:
        return str(value)


def _record_trade_run(
    store: NewsLlmRunStore,
    *,
    trigger: str,
    symbol: str | None,
    prompt_id: str | None,
    llm_log_id: str | None,
    request_payload: Mapping[str, object],
    response_payload: object,
    signals: list[NewsLlmTradeSignalEntry] | list[object],
    message: str,
    invalid_count: int = 0,
    parent_run_id: str | None = None,
    strategy_dispatch_payloads: list[Mapping[str, object]] | None = None,
) -> dict[str, object]:
    run_id = str(uuid4())
    normalized_signals = [
        signal.model_dump(mode="json", by_alias=True) if hasattr(signal, "model_dump") else dict(signal)
        for signal in signals
    ]
    request_payload_dict = dict(request_payload)
    if strategy_dispatch_payloads:
        request_payload_dict["strategy_dispatch_payloads"] = [dict(item) for item in strategy_dispatch_payloads]
    return store.save_run(
        {
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "trigger": trigger,
            "status": "success",
            "symbol": symbol,
            "prompt_id": prompt_id,
            "llm_log_id": llm_log_id,
            "request_payload": request_payload_dict,
            "response_payload": response_payload,
            "signals": normalized_signals,
            "signal_ids": [item.get("signalId") or item.get("signal_id") for item in normalized_signals if isinstance(item, dict)],
            "message": message,
            "invalid_count": invalid_count,
        }
    )


async def _build_run_responses(
    runs: list[dict[str, Any]],
    repository: NewsTradeSignalRepository | None,
) -> list[NewsLlmRunResponse]:
    signal_ids = [
        str(signal_id).strip()
        for run in runs
        for signal_id in (run.get("signal_ids") or [])
        if str(signal_id).strip()
    ]
    signal_map: dict[str, Any] = {}
    if repository is not None and signal_ids:
        for record in await repository.list_signals_by_ids(signal_ids):
            signal_map[record.signal_id] = record
    items: list[NewsLlmRunResponse] = []
    for run in runs:
        request_payload = run.get("request_payload")
        dispatched_signal_ids: set[str] = set()
        if isinstance(request_payload, Mapping):
            dispatch_payloads = request_payload.get("strategy_dispatch_payloads")
            if isinstance(dispatch_payloads, list):
                for dispatch_payload in dispatch_payloads:
                    if not isinstance(dispatch_payload, Mapping):
                        continue
                    raw_signal_id = dispatch_payload.get("signal_id") or dispatch_payload.get("signalId")
                    signal_id_text = str(raw_signal_id).strip() if raw_signal_id is not None else ""
                    if signal_id_text:
                        dispatched_signal_ids.add(signal_id_text)
        normalized_signals = []
        raw_signals = run.get("signals")
        for entry in raw_signals if isinstance(raw_signals, list) else []:
            if not isinstance(entry, Mapping):
                continue
            signal_id = str(entry.get("signalId") or entry.get("signal_id") or "").strip()
            execution = signal_map.get(signal_id)
            execution_status = getattr(execution, "execution_status", None)
            execution_reason = getattr(execution, "execution_reason", None)
            action_text = str(entry.get("action") or "").strip().lower()
            if execution_status is None and action_text == "hold":
                execution_status = "skipped"
                execution_reason = "hold_action_no_order"
            if (
                execution_status is None
                and run.get("trigger") == "regenerate_signals"
                and signal_id
                and signal_id not in dispatched_signal_ids
            ):
                execution_status = "not_dispatched"
                execution_reason = "regenerate_only_no_strategy_dispatch"
            normalized_signals.append(
                {
                    "signalId": signal_id,
                    "symbol": entry.get("symbol"),
                    "action": entry.get("action"),
                    "confidence": entry.get("confidence"),
                    "qty": entry.get("qty"),
                    "sl": entry.get("sl"),
                    "tp": entry.get("tp"),
                    "strategy": entry.get("strategy"),
                    "executionStatus": execution_status,
                    "executionOrderId": getattr(execution, "execution_order_id", None),
                    "executionReason": execution_reason,
                }
            )
        items.append(
            NewsLlmRunResponse.model_validate(
                {
                    "runId": run.get("run_id"),
                    "parentRunId": run.get("parent_run_id"),
                    "trigger": run.get("trigger"),
                    "status": run.get("status"),
                    "symbol": run.get("symbol"),
                    "promptId": run.get("prompt_id"),
                    "llmLogId": run.get("llm_log_id"),
                    "signalIds": run.get("signal_ids") or [],
                    "message": run.get("message"),
                    "invalidCount": run.get("invalid_count") or 0,
                    "requestPayload": run.get("request_payload") or {},
                    "responsePayload": run.get("response_payload"),
                    "signals": normalized_signals,
                    "createdAt": run.get("created_at"),
                    "updatedAt": run.get("updated_at"),
                }
            )
        )
    return items


async def _fetch_account_positions(
    *,
    http_request: Request,
    fallback: dict[str, object] | None,
) -> dict[str, object] | None:
    def _normalize_positions(payload: object) -> dict[str, object] | None:
        if not isinstance(payload, dict):
            return None
        raw_positions = payload.get("positions")
        if not isinstance(raw_positions, list):
            return None
        positions: list[dict[str, object]] = []
        for entry in raw_positions:
            if not isinstance(entry, Mapping):
                continue
            symbol = str(entry.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            positions.append(
                {
                    "symbol": symbol,
                    "local_symbol": entry.get("local_symbol") or entry.get("localSymbol"),
                    "position": entry.get("position"),
                    "avg_cost": entry.get("avg_cost"),
                }
            )
        return {"positions": positions}

    service_discovery = getattr(http_request.app.state, "service_discovery", None)
    if service_discovery is None:
        return _normalize_positions(fallback)
    try:
        instance = await service_discovery.get_service("account")
    except Exception:
        return _normalize_positions(fallback)
    if instance is None or not instance.url:
        return _normalize_positions(fallback)
    base_url = str(instance.url).rstrip("/")
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            response = await client.get("/positions", params={"refresh": True})
        if response.status_code >= 400:
            return _normalize_positions(fallback)
        payload = response.json()
        normalized = _normalize_positions(payload)
        if normalized is not None:
            return normalized
    except Exception:
        return _normalize_positions(fallback)
    return _normalize_positions(fallback)


def _ensure_default_templates(llm_template_store: LlmPromptTemplateStore) -> None:
    templates = llm_template_store.list_templates()
    by_key = {(entry.module, entry.id): entry for entry in templates}
    changed = False
    now = datetime.now(UTC).isoformat()
    default_trade_template = (
        "你是新闻交易分析引擎。请基于附件生成交易信号："
        "news.csv（title,published_at,symbol,content）、"
        "market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时的5m数据）、"
        "positions.csv（symbol,local_symbol,position,avg_cost）。"
        "输出 JSON：{\"signals\":[{\"symbol\":\"{{symbol}}\",\"action\":\"buy|sell|hold\","
        "\"confidence\":0~1,\"qty\":正数或null,\"sl\":价格或null,\"tp\":价格或null,"
        "\"strategy\":\"reason\"}]}。如果 action=buy 或 sell，必须给出 qty/sl/tp；"
        "如果 action=hold，则 qty/sl/tp 必须为 null。"
    )
    if (NEWS_LLM_MODULE, DEFAULT_NEWS_TRADE_PROMPT_ID) not in by_key:
        templates.append(
            LlmPromptTemplate(
                id=DEFAULT_NEWS_TRADE_PROMPT_ID,
                module=NEWS_LLM_MODULE,
                group=NEWS_LLM_TRADE_GROUP,
                name="News LLM Trade Default",
                template=default_trade_template,
                description=None,
                output_schema_hint="news trade signals json",
                enabled=True,
                updated_at=now,
            )
        )
        changed = True
    else:
        existing = by_key[(NEWS_LLM_MODULE, DEFAULT_NEWS_TRADE_PROMPT_ID)]
        if existing.template != default_trade_template or existing.group != NEWS_LLM_TRADE_GROUP:
            templates = [
                (
                    LlmPromptTemplate(
                        id=existing.id,
                        module=existing.module,
                        group=NEWS_LLM_TRADE_GROUP,
                        name=existing.name,
                        template=default_trade_template,
                        description=existing.description,
                        output_schema_hint=existing.output_schema_hint,
                        enabled=existing.enabled,
                        updated_at=now,
                    )
                    if item.module == NEWS_LLM_MODULE and item.id == DEFAULT_NEWS_TRADE_PROMPT_ID
                    else item
                )
                for item in templates
            ]
            changed = True
    if (NEWS_LLM_MODULE, DEFAULT_NEWS_SENTIMENT_PROMPT_ID) not in by_key:
        templates.append(
            LlmPromptTemplate(
                id=DEFAULT_NEWS_SENTIMENT_PROMPT_ID,
                module=NEWS_LLM_MODULE,
                group=NEWS_LLM_SENTIMENT_GROUP,
                name="News Sentiment Default",
                template=(
                    "你是金融新闻情绪分析器。请只基于附件 news.csv 逐条评分，不要合并新闻。"
                    "news.csv 字段：id,title,published_at,symbol,content。"
                    "请返回 JSON：{\"items\":[{\"id\":\"新闻ID\",\"sentiment\":-1到1之间小数,"
                    "\"tag\":\"推荐买入|推荐卖出|看涨|看跌|中性\",\"reason\":\"简短依据\"}]}"
                    "。必须为每条新闻返回一条 items 记录，id 必须与 news.csv 中原始 id 完全一致。"
                    "symbol={{symbol}}。"
                ),
                description=None,
                output_schema_hint="news sentiment json",
                enabled=True,
                updated_at=now,
            )
        )
        changed = True
    else:
        existing = by_key[(NEWS_LLM_MODULE, DEFAULT_NEWS_SENTIMENT_PROMPT_ID)]
        default_sentiment_template = (
            "你是金融新闻情绪分析器。请只基于附件 news.csv 逐条评分，不要合并新闻。"
            "news.csv 字段：id,title,published_at,symbol,content。"
            "请返回 JSON：{\"items\":[{\"id\":\"新闻ID\",\"sentiment\":-1到1之间小数,"
            "\"tag\":\"推荐买入|推荐卖出|看涨|看跌|中性\",\"reason\":\"简短依据\"}]}"
            "。必须为每条新闻返回一条 items 记录，id 必须与 news.csv 中原始 id 完全一致。"
            "symbol={{symbol}}。"
        )
        if existing.group != NEWS_LLM_SENTIMENT_GROUP or existing.template != default_sentiment_template:
            templates = [
                (
                    LlmPromptTemplate(
                        id=existing.id,
                        module=existing.module,
                        group=NEWS_LLM_SENTIMENT_GROUP,
                        name=existing.name,
                        template=default_sentiment_template,
                        description=existing.description,
                        output_schema_hint=existing.output_schema_hint,
                        enabled=existing.enabled,
                        updated_at=now,
                    )
                    if item.module == NEWS_LLM_MODULE and item.id == DEFAULT_NEWS_SENTIMENT_PROMPT_ID
                    else item
                )
                for item in templates
            ]
            changed = True
    if changed:
        llm_template_store._templates = templates
        llm_template_store._persist_file()


__all__ = ["router"]
