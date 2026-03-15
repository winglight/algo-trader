"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

import logging
import csv
import json
import httpx
from io import StringIO
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from .dependencies import (
    LlmProviderConfigStoreDependency,
    LlmPromptTemplateStoreDependency,
    LlmServiceDependency,
    NewsLlmConfigStoreDependency,
    NewsLlmPayloadBuilderDependency,
    RepositoryDependency,
    TradeSignalRepositoryDependency,
)
from .news_llm import (
    NEWS_LLM_MODULE,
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
from .news_llm_workflow import generate_news_llm_signals
from .schemas import (
    NewsLlmSignalRequest,
    NewsLlmSignalResponse,
    NewsLlmTradeSignalEntry,
    NewsLlmTradeSignalsResponse,
)
from .trade_signal_repository import NewsTradeSignalRepository
from src.llm import LlmPromptTemplate, LlmPromptTemplateStore, LlmProviderConfig, LlmProviderConfigStore, LlmService

router = APIRouter(prefix="/news-llm", tags=["News LLM"])
LOGGER = logging.getLogger(__name__)
NEWS_SENTIMENT_MODULE = "news_sentiment"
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
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
    trade_signal_repository: NewsTradeSignalRepository | None = TradeSignalRepositoryDependency,
) -> NewsLlmSignalResponse:
    _ensure_default_templates(llm_template_store)
    config = store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = _resolve_prompt_template(llm_template_store, prompt_id)
    if prompt is None and config.prompts:
        await _save_llm_prompt_templates(config, llm_template_store)
        prompt = _resolve_prompt_template(llm_template_store, prompt_id)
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

    if not llm_config_store.get_config().url:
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
        llm_service=llm_service,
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
    llm_service: LlmService = LlmServiceDependency,
    llm_config_store: LlmProviderConfigStore = LlmProviderConfigStoreDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
) -> NewsLlmPromptTestResult:
    _ensure_default_templates(llm_template_store)
    config = store.get_config()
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
        for entry in config.symbols:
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
        result = await llm_service.run(
            module=NEWS_LLM_MODULE,
            variables=payload.context,
            template_id=prompt.id,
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
    response_payload = result.json_payload if result.json_payload is not None else result.text
    response_text = _stringify_payload(response_payload)
    snippet = response_text[:2000] if response_text else None
    return NewsLlmPromptTestResult(
        ok=result.ok,
        message="LLM test executed.",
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
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
) -> NewsLlmRuntimeSnapshot:
    config = store.get_config()
    resolved_symbol = (symbol or "").strip().upper() or None
    if resolved_symbol is None:
        for entry in config.symbols:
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


@router.get("/templates", response_model=NewsLlmPromptTemplatesPayload)
def list_prompt_templates(
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmPromptTemplatesPayload:
    _ensure_default_templates(llm_template_store)
    templates = [
        _to_news_prompt_template(entry)
        for entry in llm_template_store.list_templates()
        if entry.module == NEWS_LLM_MODULE
    ]
    return NewsLlmPromptTemplatesPayload(templates=templates, updated_at=llm_template_store.updated_at)


@router.put("/templates", response_model=NewsLlmPromptTemplatesPayload)
async def replace_prompt_templates(
    payload: NewsLlmPromptTemplatesPayload,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
) -> NewsLlmPromptTemplatesPayload:
    _ensure_default_templates(llm_template_store)
    other_templates = [
        item for item in llm_template_store.list_templates() if item.module != NEWS_LLM_MODULE
    ]
    now = datetime.now(UTC).isoformat()
    news_templates = [
        LlmPromptTemplate(
            id=item.id,
            module=NEWS_LLM_MODULE,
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
        if entry.module == NEWS_LLM_MODULE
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
        if not (item.module == NEWS_LLM_MODULE and item.id == target)
    ]
    saved, updated_at = await llm_template_store.save_templates(retained)
    templates = [
        _to_news_prompt_template(entry)
        for entry in saved
        if entry.module == NEWS_LLM_MODULE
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
        if template.module == NEWS_LLM_MODULE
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
        item for item in llm_template_store.list_templates() if item.module != NEWS_LLM_MODULE
    ]
    news_templates = [
        LlmPromptTemplate(
            id=entry.id,
            module=NEWS_LLM_MODULE,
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
        name=template.name,
        template=template.template,
        updated_at=template.updated_at,
    )


def _build_preview_attachments(context: dict[str, object]) -> dict[str, str]:
    attachments: dict[str, str] = {}
    news = context.get("news")
    if isinstance(news, list):
        news_rows = [entry for entry in news if isinstance(entry, dict)]
        if news_rows:
            attachments["news.csv"] = _to_csv(
                news_rows,
                ["title", "published_at", "symbol", "content"],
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
                        "position": entry.get("position"),
                        "avg_cost": entry.get("avg_cost"),
                        "market_price": entry.get("market_price"),
                    }
                )
            attachments["positions.json"] = _stringify_payload({"positions": filtered})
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


async def _fetch_account_positions(
    *,
    http_request: Request,
    fallback: dict[str, object] | None,
) -> dict[str, object] | None:
    service_discovery = getattr(http_request.app.state, "service_discovery", None)
    if service_discovery is None:
        return fallback
    try:
        instance = await service_discovery.get_service("account")
    except Exception:
        return fallback
    if instance is None or not instance.url:
        return fallback
    base_url = str(instance.url).rstrip("/")
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            response = await client.get("/positions", params={"refresh": True})
        if response.status_code >= 400:
            return fallback
        payload = response.json()
        if isinstance(payload, dict):
            return payload
    except Exception:
        return fallback
    return fallback


def _ensure_default_templates(llm_template_store: LlmPromptTemplateStore) -> None:
    templates = llm_template_store.list_templates()
    by_key = {(entry.module, entry.id): entry for entry in templates}
    changed = False
    now = datetime.now(UTC).isoformat()
    default_trade_template = (
        "你是新闻交易分析引擎。请基于附件生成交易信号："
        "news.csv（title,published_at,symbol,content）、"
        "market_data.csv（timestamp,open,high,low,close,volume，最近开市4小时的5m数据）、"
        "positions.json（symbol,position,avg_cost,market_price）。"
        "输出 JSON：{\"signals\":[{\"symbol\":\"{{symbol}}\",\"action\":\"buy|sell|hold\","
        "\"confidence\":0~1,\"strategy\":\"reason\"}]}。"
    )
    if (NEWS_LLM_MODULE, DEFAULT_NEWS_TRADE_PROMPT_ID) not in by_key:
        templates.append(
            LlmPromptTemplate(
                id=DEFAULT_NEWS_TRADE_PROMPT_ID,
                module=NEWS_LLM_MODULE,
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
        if existing.template != default_trade_template:
            templates = [
                (
                    existing.model_copy(
                        update={"template": default_trade_template, "updated_at": now}
                    )
                    if item.module == NEWS_LLM_MODULE and item.id == DEFAULT_NEWS_TRADE_PROMPT_ID
                    else item
                )
                for item in templates
            ]
            changed = True
    if (NEWS_SENTIMENT_MODULE, DEFAULT_NEWS_SENTIMENT_PROMPT_ID) not in by_key:
        templates.append(
            LlmPromptTemplate(
                id=DEFAULT_NEWS_SENTIMENT_PROMPT_ID,
                module=NEWS_SENTIMENT_MODULE,
                name="News Sentiment Default",
                template=(
                    "你是金融新闻情绪分析器。请仅返回 JSON，格式："
                    "{\"sentiment\":-1到1之间的小数,\"reason\":\"简短依据\"}。"
                    "标题：{{title}}。摘要：{{summary}}。来源：{{source}}。标的：{{symbols}}。"
                ),
                description=None,
                output_schema_hint="news sentiment json",
                enabled=True,
                updated_at=now,
            )
        )
        changed = True
    if changed:
        llm_template_store._templates = templates
        llm_template_store._persist_file()


__all__ = ["router"]
