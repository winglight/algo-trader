"""Shared workflow helpers for the News LLM signal generation pipeline."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from uuid import uuid4

from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel

from .news_llm import (
    NEWS_LLM_MODULE,
    NEWS_LLM_TRADE_GROUP,
    NewsLlmConfig,
    NewsLlmPayloadBuilder,
    NewsLlmPromptTemplate,
)
from .schemas import NewsLlmSignalEntry
from .trade_signal_repository import NewsTradeSignalRepository
from src.llm import LlmPromptTemplate, LlmService


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class NewsLlmWorkflowResult:
    signals: list[NewsLlmSignalEntry]
    message: str
    llm_log_id: str | None
    llm_response: Mapping[str, Any]
    llm_text: str | None


async def generate_news_llm_signals(
    *,
    config: NewsLlmConfig,
    prompt: NewsLlmPromptTemplate,
    prompt_id: str,
    symbol: str,
    builder: NewsLlmPayloadBuilder,
    repository,
    llm_service: LlmService,
    trade_signal_repository: NewsTradeSignalRepository | None,
    redis_manager: RedisClientManager | None,
    redis_channel: str | None,
    max_news_items: int = 10,
    sample: str | None = None,
) -> NewsLlmWorkflowResult:
    news_items = repository.list_news(symbol=symbol, limit=max_news_items)
    payload = await builder.build_payload(
        template=prompt,
        symbol=symbol,
        news_items=news_items,
        market_data_override=config.market_data,
        position_data=config.position_data,
        sample=sample,
    )
    result = await llm_service.run(
        module=NEWS_LLM_MODULE,
        variables=payload.context,
        template_id=prompt_id,
    )
    if not result.ok:
        raise RuntimeError(result.error or "LLM request failed")
    response_payload, signals, invalid_count = parse_news_llm_signals_from_result(result, symbol)
    message = _build_signal_message(signals, invalid_count)
    await _persist_trade_signals(
        signals,
        prompt_id=prompt_id,
        repository=trade_signal_repository,
    )
    await _publish_trade_signals(
        signals,
        redis_manager=redis_manager,
        channel=redis_channel,
        prompt_id=prompt_id,
        symbol=symbol,
    )
    return NewsLlmWorkflowResult(
        signals=signals,
        message=message,
        llm_log_id=result.log_id,
        llm_response=response_payload,
        llm_text=result.text,
    )


def parse_news_llm_signals_from_result(
    result,
    symbol: str,
) -> tuple[Mapping[str, Any], list[NewsLlmSignalEntry], int]:
    response_payload = _normalize_llm_response_payload(result)
    signals, invalid_count = _parse_llm_signals(response_payload, symbol)
    return response_payload, signals, invalid_count


async def persist_news_trade_signals(
    signals: list[NewsLlmSignalEntry],
    *,
    prompt_id: str | None,
    repository: NewsTradeSignalRepository | None,
) -> None:
    await _persist_trade_signals(signals, prompt_id=prompt_id, repository=repository)


async def publish_news_trade_signals(
    signals: list[NewsLlmSignalEntry],
    *,
    redis_manager: RedisClientManager | None,
    channel: str | None,
    prompt_id: str | None,
    symbol: str | None,
) -> None:
    await _publish_trade_signals(
        signals,
        redis_manager=redis_manager,
        channel=channel,
        prompt_id=prompt_id,
        symbol=symbol,
    )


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


def _normalize_llm_response_payload(result) -> Mapping[str, Any]:
    if isinstance(result.json_payload, Mapping):
        return result.json_payload
    if isinstance(result.json_payload, list):
        return {"payload": result.json_payload}
    if isinstance(result.text, str):
        return {"content": result.text}
    return {}


def to_news_prompt_template(template: LlmPromptTemplate) -> NewsLlmPromptTemplate:
    return NewsLlmPromptTemplate(
        id=template.id,
        group=template.group or NEWS_LLM_TRADE_GROUP,
        name=template.name,
        template=template.template,
        updated_at=template.updated_at,
    )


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
        parsed = json.loads(text)
        if isinstance(parsed, str):
            nested = _parse_json_snippet(parsed)
            if nested is not None:
                return nested
        return parsed
    except json.JSONDecodeError:
        pass
    for open_char, close_char in (("{", "}"), ("[", "]")):
        start = text.find(open_char)
        end = text.rfind(close_char)
        if start == -1 or end == -1 or end <= start:
            continue
        snippet = text[start : end + 1]
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, str):
                nested = _parse_json_snippet(parsed)
                if nested is not None:
                    return nested
            return parsed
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
    qty = _coerce_positive_number(
        entry.get("qty") or entry.get("quantity") or entry.get("size") or entry.get("amount")
    )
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
    redis_manager: RedisClientManager | None,
    channel: str | None,
    prompt_id: str | None,
    symbol: str | None,
) -> None:
    if not signals:
        return
    if redis_manager is None or not channel:
        return
    publisher = PubSubChannel(redis_manager)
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


__all__ = [
    "NewsLlmWorkflowResult",
    "generate_news_llm_signals",
    "parse_news_llm_signals_from_result",
    "persist_news_trade_signals",
    "publish_news_trade_signals",
]
