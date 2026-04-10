"""Business configuration for the news service."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .config import SourceSettings
from .time_utils import NEWS_SCHEDULER_TIMEZONE, NEWS_STORAGE_TIMEZONE


class NewsSubscriptionConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbol: str
    aliases: list[str] = Field(default_factory=list)
    enabled: bool = True
    interval_minutes: int = Field(default=30, ge=1, alias="intervalMinutes")
    cron: str | None = None


class NewsSourceDefinition(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_id: str = Field(alias="sourceId")
    name: str
    type: str
    enabled: bool = True
    limit_per_symbol: int = Field(default=20, ge=1, le=200, alias="limitPerSymbol")
    providers: list[str] = Field(default_factory=list)
    url_template: str | None = Field(default=None, alias="urlTemplate")


class NewsStrategyBinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbol: str
    strategy_id: str | None = Field(default=None, alias="strategyId")
    strategy_name: str | None = Field(default=None, alias="strategyName")
    template_id: str | None = Field(default=None, alias="templateId")
    default_quantity: int = Field(default=1, ge=1, alias="defaultQuantity")
    enabled: bool = True
    auto_start: bool = Field(default=True, alias="autoStart")
    last_bound_at: str | None = Field(default=None, alias="lastBoundAt")


class NewsBusinessConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    subscriptions: list[NewsSubscriptionConfig] = Field(default_factory=list)
    sources: list[NewsSourceDefinition] = Field(default_factory=list)
    # Historical field names keep API compatibility; values are now interpreted in America/New_York.
    schedule_start_time_utc: str = Field(default="09:00", alias="scheduleStartTimeUtc")
    schedule_end_time_utc: str = Field(default="19:00", alias="scheduleEndTimeUtc")
    active_prompt_id: str | None = Field(default=None, alias="activePromptId")
    market_data: dict[str, Any] | None = Field(default=None, alias="marketData")
    position_data: dict[str, Any] | None = Field(default=None, alias="positionData")
    strategy_bindings: list[NewsStrategyBinding] = Field(default_factory=list, alias="strategyBindings")


class NewsBusinessConfigResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    config: NewsBusinessConfig
    updated_at: str | None = Field(default=None, alias="updatedAt")


class NewsBusinessConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    config: NewsBusinessConfig


@dataclass(slots=True, frozen=True)
class CronSchedule:
    expression: str

    def next_after(self, after: datetime) -> datetime:
        return next_cron_time(self.expression, after)


class NewsBusinessConfigStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()
        self._config = NewsBusinessConfig()
        self._updated_at: str | None = None
        self._load()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    def get_config(self) -> NewsBusinessConfig:
        return self._config

    def save_config(self, config: NewsBusinessConfig) -> NewsBusinessConfigResponse:
        sanitized = _sanitize_business_config(config)
        self._config = sanitized
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {"config": sanitized.model_dump(by_alias=True), "updatedAt": self._updated_at}
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return NewsBusinessConfigResponse(config=sanitized, updated_at=self._updated_at)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, Mapping):
            return
        config_payload = payload.get("config", payload)
        try:
            sanitized = _sanitize_business_config(NewsBusinessConfig.model_validate(config_payload))
        except Exception:
            return
        self._config = sanitized
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()
        normalized_payload = sanitized.model_dump(by_alias=True)
        if config_payload != normalized_payload:
            persisted_updated_at = self._updated_at or datetime.now(UTC).isoformat()
            self._updated_at = persisted_updated_at
            with self._lock:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(
                    json.dumps(
                        {
                            "config": normalized_payload,
                            "updatedAt": persisted_updated_at,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )


def resolve_news_business_config_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("NEWS_SERVICE_BUSINESS_CONFIG_PATH") or "data/news/news_config.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def build_sources_from_business_config(config: NewsBusinessConfig) -> tuple[SourceSettings, ...]:
    sources: list[SourceSettings] = []
    active_symbols = [
        entry for entry in config.subscriptions if entry.enabled and entry.symbol.strip()
    ]
    configured_sources = config.sources or _default_news_sources()
    for symbol_entry in active_symbols:
        symbol = symbol_entry.symbol.strip().upper()
        symbol_aliases = _merge_symbol_aliases(symbol, symbol_entry.aliases)
        cron = normalize_cron(symbol_entry.cron, interval_minutes=symbol_entry.interval_minutes)
        interval_minutes = max(1, int(symbol_entry.interval_minutes))
        for source_entry in configured_sources:
            if not source_entry.enabled:
                continue
            expanded = _build_source_settings_for_symbol(
                source_entry,
                symbol=symbol,
                symbol_aliases=symbol_aliases,
                cron=cron,
                interval_minutes=interval_minutes,
            )
            if expanded is not None:
                sources.append(expanded)
    return tuple(sources)


def build_subscription_news_urls(symbol: str) -> list[str]:
    token = str(symbol).strip().upper()
    if not token:
        return []
    if token in {"NQ", "MNQ"}:
        queries = [f"{token} futures", "Nasdaq futures", "E-mini Nasdaq 100 futures"]
    elif token in {"ES", "MES"}:
        queries = [f"{token} futures", "S&P 500 futures", "E-mini S&P 500 futures"]
    elif token in {"RTY", "M2K"}:
        queries = [f"{token} futures", "Russell 2000 futures"]
    else:
        queries = [f"{token} stock"]
    return [
        f"https://news.google.com/rss/search?q={query.replace(' ', '+')}&hl=en-US&gl=US&ceid=US:en"
        for query in queries
    ]


def _default_news_sources() -> list[NewsSourceDefinition]:
    return [
        NewsSourceDefinition(
            source_id="ib",
            name="IB",
            type="ib",
            enabled=True,
            limit_per_symbol=20,
            providers=[],
        ),
        NewsSourceDefinition(
            source_id="google-news",
            name="Google News",
            type="url_template",
            enabled=True,
            limit_per_symbol=20,
            url_template="https://news.google.com/rss/search?q={{query}}&hl=en-US&gl=US&ceid=US:en",
        ),
    ]


def _build_source_settings_for_symbol(
    source: NewsSourceDefinition,
    *,
    symbol: str,
    symbol_aliases: Sequence[str],
    cron: str,
    interval_minutes: int,
) -> SourceSettings | None:
    source_type = source.type.strip().lower()
    runtime_source_id = f"{source.source_id.strip().lower()}--{symbol.lower()}"
    common_schedule = {
        "cron": cron,
        "interval_minutes": interval_minutes,
    }
    common_params: dict[str, Any] = {
        "symbols": [symbol],
        "display_source_name": source.name.strip(),
        "source_definition_id": source.source_id,
        "source_definition_type": source.type,
        "limit_per_symbol": source.limit_per_symbol,
    }
    if source_type == "ib":
        common_params["providers"] = [item.strip().upper() for item in source.providers if item.strip()]
        common_params["symbol_aliases"] = list(symbol_aliases)
        return SourceSettings(
            source_id=runtime_source_id,
            type="ib",
            enabled=True,
            schedule=common_schedule,
            params=common_params,
            runtime_status={},
            interval_seconds=interval_minutes * 60,
            name=source.name.strip(),
        )
    if source_type == "url_template":
        template = str(source.url_template or "").strip()
        if not template:
            return None
        list_urls = _render_source_urls(template, symbol)
        return SourceSettings(
            source_id=runtime_source_id,
            type="web_crawler",
            enabled=True,
            schedule=common_schedule,
            params={
                **common_params,
                "list_urls": list_urls,
                "symbols_mapping": {alias: [symbol] for alias in symbol_aliases},
                "max_detail_pages": max(20, source.limit_per_symbol * 3),
                "enable_browser_fallback": False,
                "enable_rendered_detail_fallback": False,
                "rss_detail_enrichment_limit": min(source.limit_per_symbol, 5),
                "refresh_timeout_seconds": 180,
            },
            runtime_status={},
            interval_seconds=interval_minutes * 60,
            name=source.name.strip(),
        )
    return None


def _render_source_urls(template: str, symbol: str) -> list[str]:
    if "{{query}}" in template:
        return [
            template.replace("{{query}}", _encode_query_value(template, query))
            for query in _build_symbol_queries(symbol)
        ]
    return [template.replace("{{symbol}}", symbol)]


def _encode_query_value(template: str, query: str) -> str:
    return query.replace(" ", "+")


def _build_symbol_queries(symbol: str) -> list[str]:
    token = str(symbol).strip().upper()
    if token in {"NQ", "MNQ"}:
        return [f"{token} futures", "Nasdaq futures", "Nasdaq 100", "QQQ stock", "Invesco QQQ"]
    if token in {"ES", "MES"}:
        return [f"{token} futures", "S&P 500 futures", "SPY stock", "SPDR S&P 500 ETF"]
    if token in {"RTY", "M2K"}:
        return [f"{token} futures", "Russell 2000 futures", "IWM stock", "iShares Russell 2000 ETF"]
    return [f"{token} stock"]


def _build_symbol_aliases(symbol: str) -> list[str]:
    token = str(symbol).strip().upper()
    if token in {"NQ", "MNQ"}:
        return [
            "NQ",
            "MNQ",
            "NDQ",
            "NASDAQ",
            "NASDAQ 100",
            "NASDAQ-100",
            "E-MINI NASDAQ",
            "NASDAQ FUTURES",
            "QQQ",
            "INVESCO QQQ",
        ]
    if token in {"ES", "MES"}:
        return [
            "ES",
            "MES",
            "S&P 500",
            "SP 500",
            "S&P500",
            "SP500",
            "S&P FUTURES",
            "SP FUTURES",
            "SPY",
            "SPDR S&P 500 ETF",
        ]
    if token in {"RTY", "M2K"}:
        return [
            "RTY",
            "M2K",
            "RUSSELL 2000",
            "RUSSELL2000",
            "IWM",
            "ISHARES RUSSELL 2000 ETF",
        ]
    return [token]


def _merge_symbol_aliases(symbol: str, aliases: Sequence[str] | None = None) -> list[str]:
    merged = _build_symbol_aliases(symbol)
    seen = {entry.strip().upper() for entry in merged if entry.strip()}
    for raw in aliases or ():
        token = str(raw).strip().upper()
        if not token or token in seen:
            continue
        seen.add(token)
        merged.append(token)
    return merged


def normalize_cron(cron: str | None, *, interval_minutes: int) -> str:
    normalized = str(cron or "").strip()
    if normalized:
        return normalized
    minutes = max(1, int(interval_minutes))
    if 60 % minutes == 0:
        return f"*/{minutes} * * * 1-5"
    if minutes % 60 == 0:
        hours = max(1, minutes // 60)
        if hours < 24 and 24 % hours == 0:
            return f"0 */{hours} * * 1-5"
        if hours == 24:
            return "0 0 * * 1-5"
    return "*/30 * * * 1-5"


def next_cron_time(expression: str, after: datetime) -> datetime:
    parts = [part.strip() for part in expression.split() if part.strip()]
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {expression}")
    minute_matcher = _compile_cron_part(parts[0], 0, 59)
    hour_matcher = _compile_cron_part(parts[1], 0, 23)
    day_matcher = _compile_cron_part(parts[2], 1, 31)
    month_matcher = _compile_cron_part(parts[3], 1, 12)
    weekday_matcher = _compile_cron_part(parts[4], 0, 6)

    cursor = after.astimezone(NEWS_SCHEDULER_TIMEZONE).replace(second=0, microsecond=0) + timedelta(minutes=1)
    deadline = cursor + timedelta(days=366)
    while cursor <= deadline:
        if (
            minute_matcher(cursor.minute)
            and hour_matcher(cursor.hour)
            and day_matcher(cursor.day)
            and month_matcher(cursor.month)
            and weekday_matcher((cursor.weekday() + 1) % 7)
        ):
            return cursor.astimezone(NEWS_STORAGE_TIMEZONE)
        cursor += timedelta(minutes=1)
    raise ValueError(f"Unable to resolve next cron time for expression: {expression}")


def is_scheduler_weekend(moment: datetime) -> bool:
    return moment.astimezone(NEWS_SCHEDULER_TIMEZONE).weekday() >= 5


def next_non_weekend_cron_time(expression: str, after: datetime) -> datetime:
    cursor = after
    for _ in range(32):
        candidate = next_cron_time(expression, cursor)
        if not is_scheduler_weekend(candidate):
            return candidate
        cursor = candidate.replace(hour=23, minute=59, second=59, microsecond=0)
    raise ValueError(f"Unable to resolve non-weekend cron time for expression: {expression}")


def next_non_weekend_interval_time(interval_minutes: int, after: datetime) -> datetime:
    interval = max(1, int(interval_minutes))
    cursor = after.astimezone(NEWS_SCHEDULER_TIMEZONE).replace(second=0, microsecond=0) + timedelta(minutes=1)
    while True:
        day_start = cursor.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed_minutes = int((cursor - day_start).total_seconds() // 60)
        remainder = elapsed_minutes % interval
        if remainder:
            cursor += timedelta(minutes=interval - remainder)
        if not is_scheduler_weekend(cursor):
            return cursor.astimezone(NEWS_STORAGE_TIMEZONE)
        cursor = _next_weekday_midnight(cursor)


def next_non_weekend_schedule_time(
    *,
    after: datetime,
    interval_minutes: int,
    cron: str | None,
) -> datetime:
    normalized_cron = str(cron or "").strip()
    default_cron = normalize_cron(None, interval_minutes=interval_minutes)
    if normalized_cron and normalized_cron != default_cron:
        return next_non_weekend_cron_time(normalized_cron, after)
    return next_non_weekend_interval_time(interval_minutes, after)


def is_within_scheduler_window(
    moment: datetime,
    *,
    start_time_local: str | None,
    end_time_local: str | None,
) -> bool:
    start_minutes = _parse_schedule_clock_to_minutes(start_time_local, default_minutes=9 * 60)
    end_minutes = _parse_schedule_clock_to_minutes(end_time_local, default_minutes=19 * 60)
    current = moment.astimezone(NEWS_SCHEDULER_TIMEZONE)
    current_minutes = current.hour * 60 + current.minute
    if start_minutes == end_minutes:
        return True
    if start_minutes < end_minutes:
        return start_minutes <= current_minutes < end_minutes
    return current_minutes >= start_minutes or current_minutes < end_minutes


def _parse_schedule_clock_to_minutes(raw_value: str | None, *, default_minutes: int) -> int:
    text = str(raw_value or "").strip()
    if not text:
        return default_minutes
    parts = text.split(":")
    if len(parts) != 2:
        return default_minutes
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return default_minutes
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return default_minutes
    return hour * 60 + minute


def _normalize_schedule_clock(raw_value: str | None, *, fallback: str) -> str:
    minutes = _parse_schedule_clock_to_minutes(
        raw_value,
        default_minutes=_parse_schedule_clock_to_minutes(fallback, default_minutes=0),
    )
    hour = minutes // 60
    minute = minutes % 60
    return f"{hour:02d}:{minute:02d}"


def _compile_cron_part(part: str, minimum: int, maximum: int):
    values = set[int]()
    for chunk in part.split(","):
        token = chunk.strip()
        if not token:
            continue
        if token == "*":
            values.update(range(minimum, maximum + 1))
            continue
        if token.startswith("*/"):
            step = max(1, int(token[2:]))
            values.update(range(minimum, maximum + 1, step))
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            values.update(range(max(minimum, start), min(maximum, end) + 1))
            continue
        value = int(token)
        if minimum <= value <= maximum:
            values.add(value)
    if not values:
        values.update(range(minimum, maximum + 1))
    return lambda candidate: candidate in values


def _next_weekday_midnight(moment: datetime) -> datetime:
    cursor = moment.astimezone(NEWS_SCHEDULER_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    while is_scheduler_weekend(cursor):
        cursor += timedelta(days=1)
    if cursor <= moment.astimezone(NEWS_SCHEDULER_TIMEZONE):
        cursor += timedelta(days=1)
        while is_scheduler_weekend(cursor):
            cursor += timedelta(days=1)
    return cursor


def _sanitize_business_config(config: NewsBusinessConfig) -> NewsBusinessConfig:
    subscriptions: list[NewsSubscriptionConfig] = []
    seen: set[str] = set()
    for entry in config.subscriptions:
        symbol = entry.symbol.strip().upper()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        interval_minutes = max(1, int(entry.interval_minutes))
        subscriptions.append(
            NewsSubscriptionConfig(
                symbol=symbol,
                aliases=[
                    alias
                    for alias in _merge_symbol_aliases(
                        symbol,
                        [
                            item
                            for item in entry.aliases
                            if str(item).strip().upper() != symbol
                        ],
                    )
                    if alias != symbol
                ],
                enabled=bool(entry.enabled),
                interval_minutes=interval_minutes,
                cron=normalize_cron(entry.cron, interval_minutes=interval_minutes),
            )
        )
    configured_sources = config.sources or _default_news_sources()
    sources: list[NewsSourceDefinition] = []
    seen_source_ids: set[str] = set()
    for entry in configured_sources:
        source_id = str(entry.source_id or "").strip().lower()
        name = str(entry.name or "").strip()
        source_type = str(entry.type or "").strip().lower()
        if not source_id or not name or source_id in seen_source_ids:
            continue
        seen_source_ids.add(source_id)
        normalized_providers = [
            item.strip().upper() for item in entry.providers if str(item).strip()
        ]
        if source_type == "ib" and source_id == "ib" and normalized_providers == ["BRFG"]:
            normalized_providers = []
        url_template = str(entry.url_template or "").strip() or None
        sources.append(
            NewsSourceDefinition(
                source_id=source_id,
                name=name,
                type=source_type,
                enabled=bool(entry.enabled),
                limit_per_symbol=max(1, int(entry.limit_per_symbol)),
                providers=normalized_providers,
                url_template=url_template,
            )
        )
    bindings: list[NewsStrategyBinding] = []
    for entry in config.strategy_bindings:
        symbol = str(entry.symbol or "").strip().upper()
        if not symbol or symbol not in seen:
            continue
        bindings.append(
            NewsStrategyBinding(
                symbol=symbol,
                strategy_id=str(entry.strategy_id or "").strip() or None,
                strategy_name=str(entry.strategy_name or "").strip() or None,
                template_id=str(entry.template_id or "").strip() or None,
                default_quantity=max(1, int(entry.default_quantity or 1)),
                enabled=bool(entry.enabled),
                auto_start=bool(entry.auto_start),
                last_bound_at=str(entry.last_bound_at or "").strip() or None,
            )
        )
    return NewsBusinessConfig(
        subscriptions=subscriptions,
        sources=sources or _default_news_sources(),
        schedule_start_time_utc=_normalize_schedule_clock(
            _migrate_legacy_schedule_clock(config.schedule_start_time_utc, legacy_value="13:00", migrated_value="09:00"),
            fallback="09:00",
        ),
        schedule_end_time_utc=_normalize_schedule_clock(
            _migrate_legacy_schedule_clock(config.schedule_end_time_utc, legacy_value="23:00", migrated_value="19:00"),
            fallback="19:00",
        ),
        active_prompt_id=str(config.active_prompt_id or "").strip() or None,
        market_data=dict(config.market_data) if isinstance(config.market_data, Mapping) else None,
        position_data=dict(config.position_data) if isinstance(config.position_data, Mapping) else None,
        strategy_bindings=bindings,
    )


def _migrate_legacy_schedule_clock(raw_value: str | None, *, legacy_value: str, migrated_value: str) -> str | None:
    text = str(raw_value or "").strip()
    if not text:
        return raw_value
    if text == legacy_value:
        return migrated_value
    return raw_value


__all__ = [
    "CronSchedule",
    "NewsBusinessConfig",
    "NewsBusinessConfigResponse",
    "NewsBusinessConfigStore",
    "NewsBusinessConfigUpdateRequest",
    "NewsStrategyBinding",
    "NewsSourceDefinition",
    "NewsSubscriptionConfig",
    "build_sources_from_business_config",
    "build_subscription_news_urls",
    "is_scheduler_weekend",
    "is_within_scheduler_window",
    "is_weekend_utc",
    "is_within_utc_schedule_window",
    "next_cron_time",
    "next_non_weekend_cron_time",
    "next_non_weekend_interval_time",
    "next_non_weekend_schedule_time",
    "normalize_cron",
    "resolve_news_business_config_path",
]


def is_weekend_utc(moment: datetime) -> bool:
    return is_scheduler_weekend(moment)


def is_within_utc_schedule_window(
    moment: datetime,
    *,
    start_time_utc: str | None,
    end_time_utc: str | None,
) -> bool:
    return is_within_scheduler_window(
        moment,
        start_time_local=start_time_utc,
        end_time_local=end_time_utc,
    )
