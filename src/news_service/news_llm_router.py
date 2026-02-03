"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status

from .dependencies import (
    NewsLlmConfigStoreDependency,
    NewsLlmLogStoreDependency,
    NewsLlmPayloadBuilderDependency,
    RepositoryDependency,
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
from .schemas import NewsLlmSignalEntry, NewsLlmSignalRequest, NewsLlmSignalResponse

router = APIRouter(prefix="/news-llm", tags=["News LLM"])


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
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
    log_store=NewsLlmLogStoreDependency,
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


__all__ = ["router"]
