"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from uuid import uuid4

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
from .news_llm_client import NewsLlmClient
from .schemas import (
    NewsLlmSignalEntry,
    NewsLlmSignalRequest,
    NewsLlmSignalResponse,
    NewsLlmTradeSignalEntry,
    NewsLlmTradeSignalsResponse,
)
from .trade_signal_repository import NewsTradeSignalRepository
from src.redis_client.pubsub import PubSubChannel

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

    news_items = repository.list_news(symbol=symbol, limit=request.max_news_items)
    payload = await builder.build_payload(
        template=prompt,
        symbol=symbol,
        news_items=news_items,
        market_data_override=config.market_data,
        position_data=config.position_data,
        sample=request.sample,
    )
    request_payload = {
        "prompt": payload.prompt,
        "context": payload.context,
    }
    if config.llm.model:
        request_payload["model"] = config.llm.model

    client = NewsLlmClient(config.llm, log_store)
    response_payload = await client.request_completion(
        payload=request_payload,
        prompt_template_id=prompt_id,
        symbols=[symbol],
    )
    signals, invalid_count = _parse_llm_signals(response_payload, symbol)
    message = _build_signal_message(signals, invalid_count)
    await _persist_trade_signals(
        signals,
        prompt_id=prompt_id,
        repository=trade_signal_repository,
    )
    await _publish_trade_signals(
        signals,
        request=http_request,
        prompt_id=prompt_id,
        symbol=symbol,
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


def _build_signal_message(signals: list[NewsLlmSignalEntry], invalid_count: int) -> str:
    if not signals:
        return "No valid signals were extracted from the LLM response."
    if invalid_count:
        return f"Generated {len(signals)} signals; {invalid_count} entries were invalid."
    return f"Generated {len(signals)} signals."


def _parse_llm_signals(
    payload: Mapping[str, Any],
    symbol: str,
) -> tuple[list[NewsLlmSignalEntry], int]:
    candidates = _extract_signal_candidates(payload)
    if candidates is None:
        candidates = _extract_signals_from_text(payload)
    normalized = _coerce_to_list(candidates)
    results: list[NewsLlmSignalEntry] = []
    invalid_count = 0
    for entry in normalized:
        signal = _normalize_signal_entry(entry, symbol)
        if signal is None:
            invalid_count += 1
            continue
        results.append(signal)
    return results, invalid_count


def _extract_signal_candidates(payload: Mapping[str, Any]) -> Any | None:
    for key in ("signals", "signal", "data", "result"):
        if key in payload:
            return payload.get(key)
    if "choices" in payload:
        return _extract_signals_from_text(payload)
    if "payload" in payload:
        return payload.get("payload")
    if any(field in payload for field in ("action", "qty", "symbol", "strategy")):
        return payload
    return None


def _extract_signals_from_text(payload: Mapping[str, Any]) -> Any | None:
    text_candidates = list(_extract_text_payloads(payload))
    for text in text_candidates:
        parsed = _parse_json_snippet(text)
        if parsed is not None:
            return parsed
    return None


def _extract_text_payloads(payload: Mapping[str, Any]) -> Iterable[str]:
    if isinstance(payload.get("content"), str):
        yield payload["content"]
    if isinstance(payload.get("text"), str):
        yield payload["text"]
    if "choices" in payload:
        choices = payload.get("choices") or []
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, Mapping):
                    continue
                message = choice.get("message")
                if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                    yield message["content"]
                if isinstance(choice.get("text"), str):
                    yield choice["text"]
    if isinstance(payload.get("output"), str):
        yield payload["output"]
    if isinstance(payload.get("result"), str):
        yield payload["result"]


def _parse_json_snippet(text: str) -> Any | None:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for open_char, close_char in (("{", "}"), ("[", "]")):
        start = text.find(open_char)
        end = text.rfind(close_char)
        if start == -1 or end == -1 or end <= start:
            continue
        snippet = text[start : end + 1]
        try:
            return json.loads(snippet)
        except json.JSONDecodeError:
            continue
    return None


def _coerce_to_list(value: Any | None) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, Mapping)]
    if isinstance(value, Mapping):
        return [value]
    return []


def _normalize_signal_entry(entry: Mapping[str, Any], fallback_symbol: str) -> NewsLlmSignalEntry | None:
    action = _normalize_action(entry.get("action") or entry.get("side") or entry.get("signal"))
    if not action:
        return None
    symbol = _normalize_symbol(entry.get("symbol") or entry.get("ticker") or fallback_symbol)
    if not symbol:
        return None
    qty = _coerce_positive_number(entry.get("qty") or entry.get("quantity") or entry.get("size") or entry.get("amount"))
    sl = _coerce_positive_number(entry.get("sl") or entry.get("stop_loss") or entry.get("stopLoss"))
    tp = _coerce_positive_number(entry.get("tp") or entry.get("take_profit") or entry.get("takeProfit"))
    confidence = _coerce_number(entry.get("confidence") or entry.get("probability") or entry.get("score"))
    strategy = entry.get("strategy") or entry.get("plan")
    if strategy is not None and not isinstance(strategy, str):
        strategy = str(strategy)
    return NewsLlmSignalEntry(
        signal_id=str(uuid4()),
        symbol=symbol,
        action=action,
        qty=qty,
        sl=sl,
        tp=tp,
        strategy=strategy,
        confidence=confidence,
    )


def _normalize_action(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in {"buy", "long"}:
        return "buy"
    if normalized in {"sell", "short"}:
        return "sell"
    if normalized in {"hold", "flat", "neutral", "none"}:
        return "hold"
    return None


def _normalize_symbol(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def _coerce_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_positive_number(value: Any) -> float | None:
    number = _coerce_number(value)
    if number is None or number <= 0:
        return None
    return number


async def _persist_trade_signals(
    signals: list[NewsLlmSignalEntry],
    *,
    prompt_id: str | None,
    repository: NewsTradeSignalRepository | None,
) -> None:
    if repository is None:
        if signals:
            LOGGER.warning("Trade signal repository is unavailable; skipping persistence")
        return
    created_at = datetime.now(timezone.utc)
    for signal in signals:
        await repository.record_signal(
            signal_id=signal.signal_id,
            symbol=signal.symbol,
            action=signal.action,
            quantity=signal.qty,
            stop_loss=signal.sl,
            take_profit=signal.tp,
            confidence=signal.confidence,
            prompt_template_id=prompt_id,
            news_ref=signal.strategy,
            created_at=created_at,
        )


async def _publish_trade_signals(
    signals: list[NewsLlmSignalEntry],
    *,
    request: Request,
    prompt_id: str | None,
    symbol: str | None,
) -> None:
    if not signals:
        return
    manager = getattr(request.app.state, "redis_manager", None)
    settings = getattr(request.app.state, "settings", None)
    channel = getattr(getattr(settings, "publisher", None), "trade_signal_channel", None)
    if manager is None or not channel:
        return
    publisher = PubSubChannel(manager)
    for signal in signals:
        payload = {
            "type": "news_trade_signal",
            "signal_id": signal.signal_id,
            "symbol": signal.symbol,
            "action": signal.action,
            "qty": signal.qty,
            "sl": signal.sl,
            "tp": signal.tp,
            "confidence": signal.confidence,
            "prompt_id": prompt_id,
            "strategy": signal.strategy,
            "requested_symbol": symbol,
        }
        try:
            await publisher.publish(channel, payload)
        except Exception:
            LOGGER.warning("Failed to publish news trade signal to Redis", exc_info=True)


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
