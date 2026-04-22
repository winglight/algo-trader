"""News LLM configuration and payload assembly helpers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .market_data import MarketDataClient
from .schemas import NewsItem

LOGGER = logging.getLogger(__name__)

NEWS_LLM_MODULE = "news"
NEWS_LLM_TRADE_GROUP = "trade"
NEWS_LLM_SENTIMENT_GROUP = "sentiment"
_MAX_NEWS_ITEM_CONTENT_CHARS = 4000


class NewsLlmSymbolConfig(BaseModel):
    """Represents a symbol subscription for the news LLM workflow."""

    model_config = ConfigDict(populate_by_name=True)

    symbol: str
    interval_seconds: int = Field(default=900, alias="intervalSeconds")
    enabled: bool = True


class NewsLlmConnectionConfig(BaseModel):
    """Connection settings for the LLM provider."""

    model_config = ConfigDict(populate_by_name=True)

    url: str = ""
    token: str = ""
    model: str = ""
    timeout_seconds: int = Field(default=30, alias="timeoutSeconds")


class NewsLlmDataBlocks(BaseModel):
    """Optional data blocks to include in a prompt template."""

    model_config = ConfigDict(populate_by_name=True)

    market_data: bool = Field(default=True, alias="marketData")
    position_data: bool = Field(default=True, alias="positionData")
    news: bool = Field(default=True, alias="news")


class NewsLlmPromptTemplate(BaseModel):
    """Prompt template definition used to build LLM requests."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    group: str = Field(default=NEWS_LLM_TRADE_GROUP)
    name: str
    template: str
    updated_at: str | None = Field(default=None, alias="updatedAt")
    data_blocks: NewsLlmDataBlocks = Field(default_factory=NewsLlmDataBlocks, alias="dataBlocks")
    market_data_mapping: dict[str, str] = Field(
        default_factory=lambda: {"price": "price", "last": "last", "ts": "timestamp"},
        alias="marketDataMapping",
    )


class NewsLlmStrategyBinding(BaseModel):
    """Per-symbol binding to a concrete strategy instance."""

    model_config = ConfigDict(populate_by_name=True)

    symbol: str
    strategy_id: str | None = Field(default=None, alias="strategyId")
    strategy_name: str | None = Field(default=None, alias="strategyName")
    template_id: str | None = Field(default=None, alias="templateId")
    default_quantity: int = Field(default=1, alias="defaultQuantity")
    enabled: bool = True
    auto_start: bool = Field(default=True, alias="autoStart")
    last_bound_at: str | None = Field(default=None, alias="lastBoundAt")


class NewsLlmConfig(BaseModel):
    """Persisted news LLM configuration payload."""

    model_config = ConfigDict(populate_by_name=True)

    symbols: list[NewsLlmSymbolConfig] = Field(default_factory=list)
    llm: NewsLlmConnectionConfig = Field(default_factory=NewsLlmConnectionConfig)
    prompts: list[NewsLlmPromptTemplate] = Field(default_factory=list)
    active_prompt_id: str | None = Field(default=None, alias="activePromptId")
    market_data: dict[str, Any] | None = Field(default=None, alias="marketData")
    position_data: dict[str, Any] | None = Field(default=None, alias="positionData")
    strategy_bindings: list[NewsLlmStrategyBinding] = Field(default_factory=list, alias="strategyBindings")


class NewsLlmConfigResponse(BaseModel):
    """Response returned when reading or updating the news LLM config."""

    model_config = ConfigDict(populate_by_name=True)

    config: NewsLlmConfig
    updated_at: str | None = Field(default=None, alias="updatedAt")


class NewsLlmConfigUpdateRequest(BaseModel):
    """Request payload used when updating the news LLM config."""

    model_config = ConfigDict(populate_by_name=True)

    config: NewsLlmConfig


class NewsLlmPromptTestRequest(BaseModel):
    """Request payload used to test a prompt template."""

    model_config = ConfigDict(populate_by_name=True)

    prompt_id: str | None = Field(default=None, alias="promptId")
    sample: str = ""
    symbol: str | None = None
    max_news_items: int = Field(default=20, alias="maxNewsItems", ge=1, le=50)
    run_llm: bool = Field(default=True, alias="runLlm")
    market_data: dict[str, Any] | None = Field(default=None, alias="marketData")
    position_data: dict[str, Any] | None = Field(default=None, alias="positionData")


class NewsLlmPromptTestResult(BaseModel):
    """Response returned when testing a prompt template."""

    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    message: str
    response_snippet: str | None = Field(default=None, alias="responseSnippet")
    rendered_prompt: str | None = Field(default=None, alias="renderedPrompt")
    payload_context: dict[str, Any] = Field(default_factory=dict, alias="payloadContext")
    attachments: dict[str, str] = Field(default_factory=dict)
    llm_response: Any = Field(default=None, alias="llmResponse")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")


class NewsLlmRuntimeSnapshot(BaseModel):
    """Runtime market and position snapshots assembled by news service."""

    model_config = ConfigDict(populate_by_name=True)

    symbol: str | None = None
    market_data: dict[str, Any] | None = Field(default=None, alias="marketData")
    position_data: dict[str, Any] | None = Field(default=None, alias="positionData")
    updated_at: str | None = Field(default=None, alias="updatedAt")


@dataclass
class NewsLlmPayload:
    """Container holding the rendered prompt and its context payload."""

    prompt: str
    context: dict[str, Any]


class NewsLlmConfigStore:
    """File-backed storage for news LLM configuration."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._config = NewsLlmConfig()
        self._updated_at: str | None = None
        self._load()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    def get_config(self) -> NewsLlmConfig:
        return self._config

    def save_config(self, config: NewsLlmConfig) -> NewsLlmConfigResponse:
        self._config = config
        self._updated_at = datetime.now(UTC).isoformat()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "config": config.model_dump(by_alias=True),
            "updatedAt": self._updated_at,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return NewsLlmConfigResponse(config=config, updated_at=self._updated_at)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            LOGGER.warning("Failed to load news LLM config from %s", self._path)
            return
        if isinstance(payload, Mapping):
            config_payload = payload.get("config", payload)
            try:
                self._config = NewsLlmConfig.model_validate(config_payload)
            except Exception:
                LOGGER.warning("Invalid news LLM config payload at %s", self._path)
            updated_at = payload.get("updatedAt")
            if isinstance(updated_at, str) and updated_at.strip():
                self._updated_at = updated_at.strip()
            elif not self._updated_at:
                try:
                    self._updated_at = datetime.fromtimestamp(self._path.stat().st_mtime, tz=UTC).isoformat()
                except OSError:
                    self._updated_at = None


class NewsLlmPayloadBuilder:
    """Builds LLM prompt payloads based on template configuration."""

    def __init__(self, market_data_client: MarketDataClient | None = None) -> None:
        self._market_data_client = market_data_client

    async def build_payload(
        self,
        *,
        template: NewsLlmPromptTemplate,
        symbol: str | None,
        news_items: Sequence[NewsItem],
        market_data_override: Mapping[str, Any] | None,
        position_data: Mapping[str, Any] | None,
        prefer_latest_market_data: bool = False,
        sample: str | None = None,
    ) -> NewsLlmPayload:
        context: dict[str, Any] = {}
        if symbol:
            context["symbol"] = symbol
        if sample:
            context["sample"] = sample

        data_blocks = template.data_blocks
        news_block = self._build_news_block(news_items, sample=sample)
        if data_blocks.news:
            context["news"] = news_block

        market_block = None
        if data_blocks.market_data:
            market_block = await self._resolve_market_data(
                symbol,
                market_data_override,
                prefer_latest_market_data=prefer_latest_market_data,
            )
            if market_block:
                context["market_data"] = market_block

        if data_blocks.position_data and position_data is not None:
            position_block = self._build_position_block(position_data)
            if position_block:
                context["position_data"] = position_block

        files = self._build_attachment_files(
            news_block=news_block if data_blocks.news else None,
            market_block=market_block if data_blocks.market_data else None,
            position_block=context.get("position_data") if data_blocks.position_data else None,
        )
        if files:
            context["files"] = files

        market_mapping = template.market_data_mapping or {}
        if market_block and market_mapping:
            for variable, source in market_mapping.items():
                value = _get_nested_value(market_block, source)
                if value is None:
                    continue
                if isinstance(value, datetime):
                    context[variable] = value.isoformat()
                else:
                    context[variable] = value

        prompt = _render_prompt(template.template, context, data_blocks)
        return NewsLlmPayload(prompt=prompt, context=context)

    @staticmethod
    def _build_news_block(
        news_items: Sequence[NewsItem],
        *,
        sample: str | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for item in news_items:
            symbol_value = item.symbols[0] if item.symbols else ""
            content_value = item.content or item.summary or ""
            items.append(
                {
                    "id": item.id,
                    "title": item.title,
                    "content": _truncate_news_content(content_value),
                    "symbol": symbol_value,
                    "published_at": item.published_at.isoformat(),
                }
            )
        if not items and sample:
            items.append(
                {
                    "id": "sample",
                    "title": "Sample",
                    "content": sample,
                    "symbol": "",
                    "published_at": datetime.now(UTC).isoformat(),
                }
            )
        return items

    async def _resolve_market_data(
        self,
        symbol: str | None,
        override: Mapping[str, Any] | None,
        *,
        prefer_latest_market_data: bool = False,
    ) -> dict[str, Any] | None:
        if prefer_latest_market_data and symbol and self._market_data_client is not None:
            bars = await self._market_data_client.fetch_recent_bars(
                symbol,
                timeframe="5m",
                duration_hours=4,
            )
            return bars or None
        if override:
            return dict(override)
        if not symbol or self._market_data_client is None:
            return None
        bars = await self._market_data_client.fetch_recent_bars(
            symbol,
            timeframe="5m",
            duration_hours=4,
        )
        return bars or None

    @staticmethod
    def _build_position_block(
        position_data: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        raw_positions = position_data.get("positions")
        if not isinstance(raw_positions, list):
            return None
        items: list[dict[str, Any]] = []
        for entry in raw_positions:
            if not isinstance(entry, Mapping):
                continue
            symbol_value = str(entry.get("symbol") or "").strip().upper()
            if not symbol_value:
                continue
            items.append(
                {
                    "symbol": symbol_value,
                    "local_symbol": entry.get("local_symbol") or entry.get("localSymbol"),
                    "position": entry.get("position"),
                    "avg_cost": entry.get("avg_cost"),
                }
            )
        return {"positions": items}

    @staticmethod
    def _build_attachment_files(
        *,
        news_block: Sequence[Mapping[str, Any]] | None,
        market_block: Mapping[str, Any] | None,
        position_block: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        if news_block:
            files.append(
                {
                    "name": "news.csv",
                    "format": "csv",
                    "content": _to_csv(
                        news_block,
                        ["id", "title", "published_at", "symbol", "content"],
                    ),
                }
            )
        if isinstance(market_block, Mapping):
            bars = market_block.get("bars")
            if isinstance(bars, Sequence):
                rows = [entry for entry in bars if isinstance(entry, Mapping)]
                if rows:
                    files.append(
                        {
                            "name": "market_data.csv",
                            "format": "csv",
                            "content": _to_csv(
                                rows,
                                ["timestamp", "open", "high", "low", "close", "volume"],
                            ),
                        }
                    )
        if isinstance(position_block, Mapping):
            positions = position_block.get("positions")
            if isinstance(positions, Sequence):
                rows = [entry for entry in positions if isinstance(entry, Mapping)]
                if rows:
                    files.append(
                        {
                            "name": "positions.csv",
                            "format": "csv",
                            "content": _to_csv(
                                rows,
                                ["symbol", "local_symbol", "position", "avg_cost"],
                            ),
                        }
                    )
        return files


def _render_prompt(
    template: str,
    context: Mapping[str, Any],
    data_blocks: NewsLlmDataBlocks,
) -> str:
    rendered = template
    for key, value in context.items():
        placeholder = f"{{{{{key}}}}}"
        if placeholder in rendered:
            rendered = rendered.replace(placeholder, _format_prompt_value(value))

    attached_file_names = {
        str(item.get("name") or "").strip()
        for item in context.get("files", [])
        if isinstance(item, Mapping)
    }

    appended: list[str] = []
    if data_blocks.news and "{{news}}" not in template and "news.csv" not in attached_file_names:
        news_value = context.get("news")
        if news_value is not None:
            appended.append(f"新闻列表: {_format_prompt_value(news_value)}")
    if (
        data_blocks.market_data
        and "{{market_data}}" not in template
        and "market_data.csv" not in attached_file_names
    ):
        market_value = context.get("market_data")
        if market_value is not None:
            appended.append(f"市场数据: {_format_prompt_value(market_value)}")
    if (
        data_blocks.position_data
        and "{{position_data}}" not in template
        and "positions.csv" not in attached_file_names
    ):
        position_value = context.get("position_data")
        if position_value is not None:
            appended.append(f"持仓数据: {_format_prompt_value(position_value)}")
    if appended:
        if rendered and not rendered.endswith("\n"):
            rendered = f"{rendered}\n"
        rendered = rendered + "\n".join(appended)
    return rendered


def _format_prompt_value(value: Any) -> str:
    if isinstance(value, (Mapping, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except TypeError:
            return str(value)
    return str(value)


def _to_csv(rows: Sequence[Mapping[str, Any]], fieldnames: Sequence[str]) -> str:
    output = ["{}".format(",".join(fieldnames))]
    for row in rows:
        values: list[str] = []
        for field in fieldnames:
            value = row.get(field)
            if value is None:
                values.append("")
                continue
            text = str(value).replace('"', '""')
            if any(token in text for token in [",", "\n", "\r", '"']):
                text = f'"{text}"'
            values.append(text)
        output.append(",".join(values))
    return "\n".join(output) + "\n"


def _get_nested_value(source: Mapping[str, Any], path: str) -> Any:
    if not path:
        return None
    current: Any = source
    for segment in path.split("."):
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        else:
            return None
    return current


def _truncate_news_content(value: str) -> str:
    text = str(value or "")
    if len(text) <= _MAX_NEWS_ITEM_CONTENT_CHARS:
        return text
    return text[:_MAX_NEWS_ITEM_CONTENT_CHARS].rstrip() + "...[truncated]"


__all__ = [
    "NEWS_LLM_MODULE",
    "NEWS_LLM_TRADE_GROUP",
    "NEWS_LLM_SENTIMENT_GROUP",
    "NewsLlmConfig",
    "NewsLlmConfigResponse",
    "NewsLlmConfigStore",
    "NewsLlmConfigUpdateRequest",
    "NewsLlmConnectionConfig",
    "NewsLlmDataBlocks",
    "NewsLlmPayload",
    "NewsLlmPayloadBuilder",
    "NewsLlmPromptTemplate",
    "NewsLlmPromptTestRequest",
    "NewsLlmPromptTestResult",
    "NewsLlmRuntimeSnapshot",
    "NewsLlmSymbolConfig",
]
