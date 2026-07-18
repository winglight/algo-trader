"""Screener execution and scheduling helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from zoneinfo import ZoneInfo

from .registry import StrategyScheduleModel
from .schedule import StrategySchedule
from .screener_repository import ScreenerResultRepository
from .watchlist_repository import WatchlistRepository
from .repository import StrategyRepository
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

LOGGER = logging.getLogger(__name__)

_DEFAULT_MARKET_TIMEZONE = "America/New_York"
_MARKET_OPEN_TIME = time(9, 30)
_MARKET_CLOSE_TIME = time(16, 0)
_METADATA_KEYS = ("instrumentTypes", "locationCodes", "scanCodes", "filterDefinitions")


def _normalise_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _extract_child_text(
    element: ET.Element,
    tag_candidates: set[str],
    *,
    attribute_candidates: set[str] | None = None,
) -> str | None:
    for child in element:
        tag = _local_tag(child.tag).lower()
        if tag in tag_candidates:
            text = _normalise_text(child.text)
            if text:
                return text
    if attribute_candidates:
        for attr in attribute_candidates:
            for key in (attr, attr.lower(), attr.upper()):
                text = _normalise_text(element.attrib.get(key))
                if text:
                    return text
    return None


def _iter_list_items(
    root: ET.Element, list_tags: set[str], item_tags: set[str]
) -> list[ET.Element]:
    candidates: list[ET.Element] = []
    for element in root.iter():
        if _local_tag(element.tag).lower() in list_tags:
            for child in list(element):
                if _local_tag(child.tag).lower() in item_tags:
                    candidates.append(child)
    if candidates:
        return candidates
    # Fallback: item tags might appear without list wrapper.
    return [element for element in root.iter() if _local_tag(element.tag).lower() in item_tags]


def _parse_scanner_options(
    root: ET.Element,
    *,
    list_tags: set[str],
    item_tags: set[str],
    value_tags: set[str],
    label_tags: set[str],
    description_tags: set[str],
    attribute_tags: set[str],
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in _iter_list_items(root, list_tags, item_tags):
        value = _extract_child_text(item, value_tags, attribute_candidates=attribute_tags)
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        description = _extract_child_text(item, description_tags, attribute_candidates=attribute_tags)
        label = _extract_child_text(item, label_tags, attribute_candidates=attribute_tags)
        options.append(
            {
                "value": value,
                "label": label or description or value,
                "description": description,
            }
        )
    return options


def _find_child_text(element: ET.Element, *tag_names: str) -> str | None:
    wanted = {name.lower() for name in tag_names}
    for child in list(element):
        tag = _local_tag(child.tag).lower()
        if tag in wanted:
            text = _normalise_text(child.text)
            if text:
                return text
    return None


def _parse_scanner_metadata(raw: str | None) -> dict[str, list[dict[str, Any]]]:
    if not raw:
        return {"instrumentTypes": [], "locationCodes": [], "scanCodes": []}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {"instrumentTypes": [], "locationCodes": [], "scanCodes": []}

    instrument_types: list[dict[str, Any]] = []
    seen_instruments: set[str] = set()
    for element in root.iter():
        if _local_tag(element.tag).lower() != "instrument":
            continue
        value = _find_child_text(element, "type", "code") or _extract_child_text(
            element, {"type", "code"}, attribute_candidates={"type", "code"}
        )
        if not value:
            continue
        key = value.lower()
        if key in seen_instruments:
            continue
        seen_instruments.add(key)
        label = _find_child_text(element, "name", "displayName", "shortName") or value
        description = _find_child_text(element, "group") or None
        raw_filters: list[str] = []
        for child in list(element):
            if _local_tag(child.tag).lower() != "filters":
                continue
            text = _normalise_text(child.text)
            if text:
                raw_filters.append(text)
        filters: list[str] = []
        if raw_filters:
            for raw in raw_filters:
                filters.extend(
                    [entry.strip() for entry in raw.split(",") if entry.strip()]
                )
        instrument_types.append(
            {
                "value": value,
                "label": label,
                "description": description,
                "filters": sorted(set(filters)) if filters else [],
            }
        )

    location_codes: list[dict[str, Any]] = []
    seen_locations: set[str] = set()
    for element in root.iter():
        if _local_tag(element.tag).lower() != "location":
            continue
        value = _find_child_text(element, "locationCode", "code") or _extract_child_text(
            element, {"locationcode", "code"}, attribute_candidates={"locationCode", "code", "location"}
        )
        if not value:
            continue
        key = value.lower()
        if key in seen_locations:
            continue
        seen_locations.add(key)
        label = _find_child_text(element, "displayName", "name") or value
        instruments = _find_child_text(element, "instruments")
        route_exchange = _find_child_text(element, "routeExchange")
        details = [part for part in (instruments, route_exchange) if part]
        description = " | ".join(details) if details else None
        location_codes.append(
            {
                "value": value,
                "label": label,
                "description": description,
            }
        )

    scan_codes: list[dict[str, Any]] = []
    seen_scans: set[str] = set()
    for element in root.iter():
        if _local_tag(element.tag).lower() != "scantype":
            continue
        value = _find_child_text(element, "scanCode", "code") or _extract_child_text(
            element, {"scancode", "code"}, attribute_candidates={"scanCode", "code"}
        )
        if not value:
            continue
        key = value.lower()
        if key in seen_scans:
            continue
        seen_scans.add(key)
        label = _find_child_text(element, "searchName", "displayName", "name") or value
        instruments = _find_child_text(element, "instruments")
        description = _find_child_text(element, "description") or _find_child_text(
            element, "searchName"
        )
        if instruments:
            suffix = f"Applies to: {instruments}"
            description = f"{description} | {suffix}" if description else suffix
        scan_codes.append(
            {
                "value": value,
                "label": label,
                "description": description,
                "instruments": [
                    item.strip()
                    for item in instruments.split(",")
                    if item.strip()
                ]
                if instruments
                else [],
            }
        )

    filter_definitions: list[dict[str, Any]] = []
    seen_filters: set[str] = set()
    for element in root.iter():
        tag = _local_tag(element.tag).lower()
        if tag not in {"rangefilter", "simplefilter"}:
            continue
        filter_group = _find_child_text(element, "id") or _extract_child_text(
            element, {"id"}, attribute_candidates={"id"}
        )
        category = _find_child_text(element, "category")
        for child in list(element):
            if _local_tag(child.tag) != "AbstractField":
                continue
            code = _find_child_text(child, "code", "id") or _extract_child_text(
                child, {"code", "id"}, attribute_candidates={"code", "id"}
            )
            if not code:
                continue
            key = code.lower()
            if key in seen_filters:
                continue
            seen_filters.add(key)
            label = _find_child_text(child, "displayName", "label", "name") or code
            description = category or None

            def _to_float(value: str | None) -> float | None:
                if value is None:
                    return None
                try:
                    return float(value)
                except ValueError:
                    return None

            min_val = _to_float(_find_child_text(child, "minValue"))
            max_val = _to_float(_find_child_text(child, "maxValue"))
            step = _to_float(_find_child_text(child, "increment"))
            filter_definitions.append(
                {
                    "name": code,
                    "label": label,
                    "type": "number",
                    "description": description,
                    "group": filter_group,
                    "min": min_val,
                    "max": max_val,
                    "step": step,
                }
            )

    return {
        "instrumentTypes": instrument_types,
        "locationCodes": location_codes,
        "scanCodes": scan_codes,
        "filterDefinitions": filter_definitions,
    }


def _metadata_has_options(payload: Mapping[str, Any]) -> bool:
    return any(
        isinstance(payload.get(key), list) and len(payload.get(key) or []) > 0
        for key in _METADATA_KEYS
    )


def _extract_metadata_lists(payload: Mapping[str, Any]) -> dict[str, list[Any]]:
    def _list_or_empty(value: Any) -> list[Any]:
        if isinstance(value, list):
            return list(value)
        return []

    return {
        "instrumentTypes": _list_or_empty(
            payload.get("instrumentTypes", payload.get("instruments"))
        ),
        "locationCodes": _list_or_empty(
            payload.get("locationCodes", payload.get("locations"))
        ),
        "scanCodes": _list_or_empty(
            payload.get("scanCodes", payload.get("scan_codes"))
        ),
        "filterDefinitions": _list_or_empty(
            payload.get("filterDefinitions", payload.get("filters"))
        ),
    }


def _load_scanner_metadata_fallback() -> tuple[dict[str, Any], Any] | None:
    root = Path(__file__).resolve().parents[2]
    candidate_paths = (
        root / "config" / "scanner_metadata_fallback.json",
        root / "src" / "config" / "scanner_metadata_fallback.json",
    )
    for path in candidate_paths:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.debug(
                "Failed to parse scanner metadata fallback file: %s",
                path,
                exc_info=True,
            )
            continue
        if not isinstance(payload, Mapping):
            continue
        parsed = _extract_metadata_lists(payload)
        if _metadata_has_options(parsed):
            return parsed, payload
    return None


def _split_scanner_profile(
    profile: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    core_keys = {
        "instrument",
        "location_code",
        "scan_code",
        "number_of_rows",
        "scanCode",
        "locationCode",
        "numberOfRows",
    }
    filter_keys = {"filters", "tag_filters", "tagFilters"}
    payload: dict[str, Any] = {}
    tag_filters: list[dict[str, Any]] = []
    raw_filters: list[Any] = []

    for key, value in profile.items():
        if value is None or value == "":
            continue
        if key in filter_keys:
            if isinstance(value, list):
                raw_filters.extend(value)
            continue
        if key in core_keys:
            if key in {"number_of_rows", "numberOfRows"}:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    pass
            payload[key] = value
            continue
        tag_filters.append({"tag": str(key), "value": value})

    for entry in raw_filters:
        if not isinstance(entry, Mapping):
            continue
        tag = entry.get("tag") or entry.get("name") or entry.get("field")
        value = entry.get("value") if "value" in entry else entry.get("tagValue")
        if tag is None or value is None:
            continue
        tag_filters.append({"tag": str(tag), "value": value})

    return payload, tag_filters


@dataclass(slots=True)
class ScreenerScheduleEntry:
    strategy_id: int
    schedule: StrategySchedule
    timezone: str


@dataclass(slots=True)
class ScreenerRunSummary:
    run_id: str
    strategy_id: int
    run_at: datetime
    trading_date: date
    result_count: int
    symbols: list[Mapping[str, Any]] = field(default_factory=list)


class ScreenerService:
    """Run IB screeners, persist results, and update prices."""

    def __init__(
        self,
        *,
        strategy_repository: StrategyRepository,
        screener_repository: ScreenerResultRepository,
        watchlist_repository: WatchlistRepository | None = None,
        market_data_client: MarketDataServiceClient | None = None,
        pubsub_channel: PubSubChannel | None = None,
        metadata_cache_path: str | None = None,
        results_channel: str | None = None,
        market_timezone: str | None = None,
        default_profile: Mapping[str, Any] | None = None,
    ) -> None:
        self._strategy_repository = strategy_repository
        self._screener_repository = screener_repository
        self._watchlist_repository = watchlist_repository
        self._market_data_client = market_data_client
        self._pubsub_channel = pubsub_channel
        self._metadata_cache_path = metadata_cache_path
        self._results_channel = results_channel or "strategy.screener"
        self._market_timezone = market_timezone or _DEFAULT_MARKET_TIMEZONE
        self._default_profile = dict(default_profile or {})
        self._schedule_entries: dict[int, ScreenerScheduleEntry] = {}
        self._last_run_dates: dict[int, date] = {}
        self._scheduler_task: asyncio.Task | None = None
        self._price_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    def register_strategy(self, strategy_id: int, schedule_payload: Mapping[str, Any] | None) -> None:
        if not schedule_payload:
            self._schedule_entries.pop(strategy_id, None)
            return
        schedule = self._build_schedule(schedule_payload)
        timezone_name = getattr(schedule, "timezone", None) or self._market_timezone
        self._schedule_entries[strategy_id] = ScreenerScheduleEntry(
            strategy_id=strategy_id,
            schedule=schedule,
            timezone=timezone_name,
        )

    def unregister_strategy(self, strategy_id: int) -> None:
        self._schedule_entries.pop(strategy_id, None)
        self._last_run_dates.pop(strategy_id, None)

    async def start(self) -> None:
        if self._scheduler_task is not None:
            return
        self._stop_event.clear()
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(), name="screener-scheduler"
        )
        self._price_task = asyncio.create_task(
            self._price_update_loop(), name="screener-price-updater"
        )

    async def shutdown(self) -> None:
        self._stop_event.set()
        for task in (self._scheduler_task, self._price_task):
            if task is None:
                continue
            task.cancel()
        for task in (self._scheduler_task, self._price_task):
            if task is None:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._scheduler_task = None
        self._price_task = None
        if self._market_data_client is not None:
            try:
                await self._market_data_client.aclose()
            except Exception:
                LOGGER.debug("Failed to close screener market data client", exc_info=True)

    async def get_metadata(self) -> dict[str, Any]:
        def _build_payload(
            source: str,
            raw: str | Mapping[str, Any] | None,
            parsed: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            resolved = (
                dict(parsed)
                if parsed is not None
                else _parse_scanner_metadata(raw if isinstance(raw, str) else None)
            )
            payload = {"source": source, "metadata": raw}
            payload.update(resolved)
            return payload

        fallback_payload = _load_scanner_metadata_fallback()
        fallback_parsed = fallback_payload[0] if fallback_payload else None
        fallback_raw = fallback_payload[1] if fallback_payload else None

        if self._metadata_cache_path:
            try:
                with open(self._metadata_cache_path, "r", encoding="utf-8") as handle:
                    cached = handle.read()
                if cached:
                    cached_parsed = _parse_scanner_metadata(cached)
                    if _metadata_has_options(cached_parsed):
                        return _build_payload("cache", cached, parsed=cached_parsed)
            except FileNotFoundError:
                pass
            except Exception:
                LOGGER.debug("Failed to read screener metadata cache", exc_info=True)

        if self._market_data_client is None:
            LOGGER.error("MarketDataServiceClient not initialized, cannot fetch scanner metadata")
            if fallback_parsed is not None and fallback_raw is not None:
                return _build_payload("fallback", fallback_raw, parsed=fallback_parsed)
            return _build_payload("error", None)

        metadata: str | None = None
        try:
            metadata = await self._market_data_client.get_scanner_parameters()
        except Exception:
            LOGGER.exception("Failed to fetch scanner parameters from market data service")

        if metadata:
            parsed_metadata = _parse_scanner_metadata(metadata)
            if _metadata_has_options(parsed_metadata):
                if self._metadata_cache_path:
                    try:
                        with open(self._metadata_cache_path, "w", encoding="utf-8") as handle:
                            handle.write(metadata)
                    except Exception:
                        LOGGER.debug("Failed to write screener metadata cache", exc_info=True)
                return _build_payload("market_data_service", metadata, parsed=parsed_metadata)
            LOGGER.warning(
                "Scanner metadata fetched but parsed options are empty, falling back to static metadata"
            )

        if fallback_parsed is not None and fallback_raw is not None:
            return _build_payload("fallback", fallback_raw, parsed=fallback_parsed)

        if metadata:
            return _build_payload("market_data_service", metadata)
        return _build_payload("error", None)

    async def run_screener(
        self, strategy_id: int, *, manual: bool = False
    ) -> ScreenerRunSummary:
        record = await self._strategy_repository.get_record(strategy_id)
        if record is None:
            raise ValueError(f"Strategy {strategy_id} not found")
        config = record.to_config()
        profile = dict(self._default_profile)
        if config.screener_profile:
            profile.update(config.screener_profile)
        schedule_payload = config.screener_schedule or {}
        run_at = datetime.now(timezone.utc)
        trading_date = self._resolve_trading_date(run_at, schedule_payload)
        try:
            local_tz = ZoneInfo(schedule_payload.get("timezone") or self._market_timezone)
            local_run = run_at.astimezone(local_tz)
            LOGGER.warning(
                "Screener run started | id=%s strategy=%s run_at=%s local_run=%s trading_date=%s manual=%s",
                record.id,
                record.title,
                run_at.isoformat(),
                local_run.isoformat(),
                trading_date.isoformat(),
                manual,
            )
        except Exception:
            LOGGER.debug("Failed to log screener run timing", exc_info=True)
        symbols = await self._execute_scan(profile)
        run_id = uuid4().hex

        result_record = await self._screener_repository.create_result(
            strategy_ref_id=record.id,
            run_id=run_id,
            run_at=run_at,
            trading_date=trading_date,
            screener_profile=profile,
            screener_schedule=schedule_payload,
            symbols=symbols,
        )

        if self._watchlist_repository is not None:
            try:
                watchlist_symbols: list[str] = []
                for index, entry in enumerate(symbols):
                    raw_symbol = entry.get("symbol")
                    if raw_symbol is None:
                        continue
                    symbol_text = str(raw_symbol).strip().upper()
                    if not symbol_text:
                        continue
                    watchlist_symbols.append(symbol_text)
                await self._watchlist_repository.replace_screener_group_symbols(
                    strategy_ref_id=record.id,
                    strategy_name=record.title,
                    symbols=watchlist_symbols,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to sync screener symbols into watchlist | strategy_id=%s run_id=%s",
                    record.id,
                    run_id,
                )

        summary = ScreenerRunSummary(
            run_id=run_id,
            strategy_id=record.id,
            run_at=result_record.run_at,
            trading_date=result_record.trading_date,
            result_count=len(symbols),
            symbols=symbols,
        )
        if not symbols:
            LOGGER.warning(
                "Screener run produced no symbols | id=%s strategy=%s run_id=%s trading_date=%s profile=%s",
                record.id,
                record.title,
                run_id,
                trading_date.isoformat(),
                profile,
            )
        await self._publish_event(
            "screener_run_completed",
            {
                "strategy_id": record.id,
                "run_id": run_id,
                "run_at": result_record.run_at.isoformat(),
                "trading_date": result_record.trading_date.isoformat(),
                "result_count": len(symbols),
                "manual": manual,
            },
        )
        return summary

    async def update_prices(self, trading_date: date) -> int:
        pending = await self._screener_repository.list_pending_price_updates(trading_date)
        if not pending:
            return 0
        if self._market_data_client is None:
            LOGGER.debug("Market data client unavailable for screener price updates")
            return 0
        updated = 0
        for record in pending:
            prices = await self._fetch_daily_prices(record.symbol, trading_date)
            if prices is None:
                continue
            open_price, close_price = prices
            return_rate = None
            if open_price is not None and close_price is not None and open_price != 0:
                return_rate = (close_price - open_price) / open_price
            await self._screener_repository.update_symbol_prices(
                record.id,
                open_price=open_price,
                close_price=close_price,
                return_rate=return_rate,
            )
            updated += 1
        if updated:
            await self._publish_event(
                "screener_prices_updated",
                {"trading_date": trading_date.isoformat(), "updated": updated},
            )
        return updated

    async def _execute_scan(self, profile: Mapping[str, Any]) -> list[dict[str, Any]]:
        payload, tag_filters = _split_scanner_profile(profile)
        try:
            instrument = payload.get("instrument")
            location = payload.get("location_code") or payload.get("locationCode")
            scan_code = payload.get("scan_code") or payload.get("scanCode")
            number_of_rows = payload.get("number_of_rows") or payload.get("numberOfRows")
            LOGGER.info(
                "Executing screener scan | instrument=%s location=%s scan_code=%s rows=%s filters=%s",
                instrument,
                location,
                scan_code,
                number_of_rows,
                len(tag_filters),
            )
            if tag_filters:
                LOGGER.warning(
                    "Screener scan filter tags | tags=%s",
                    tag_filters,
                )
        except Exception:
            LOGGER.debug("Failed to log screener scan profile", exc_info=True)
        
        if self._market_data_client is None:
            LOGGER.error("MarketDataServiceClient not initialized, cannot execute scanner")
            return []

        try:
            results = await self._market_data_client.run_scanner(
                payload,
                filter_options=tag_filters,
            )
        except Exception as exc:
            LOGGER.exception("Scanner request failed via market data service: %s", exc)
            raise
        
        if not results:
            LOGGER.warning(
                "Scanner returned 0 results | payload=%s tag_filters=%s",
                payload,
                tag_filters,
            )
        LOGGER.info("Screener scan completed | results=%s", len(results))
        normalized: list[dict[str, Any]] = []
        for index, entry in enumerate(results):
            if index == 0:
                try:
                    LOGGER.warning("IB scanner sample entry | raw=%s", entry)
                except Exception:
                    LOGGER.debug("Failed to log IB scanner sample entry", exc_info=True)
            symbol = (
                entry.get("symbol")
                or entry.get("localSymbol")
                or entry.get("symbol_raw")
                or ""
            )
            symbol = str(symbol).strip()
            if not symbol:
                continue
            normalized.append(
                {
                    "symbol": symbol,
                    "rank": entry.get("rank", index + 1),
                    "metadata": entry,
                }
            )
        try:
            if normalized:
                LOGGER.warning(
                    "Screener normalized symbols | count=%s sample=%s",
                    len(normalized),
                    normalized[0],
                )
        except Exception:
            LOGGER.debug("Failed to log normalized screener symbols", exc_info=True)
        if results and not normalized:
            LOGGER.warning(
                "IB scanner results lacked symbols | payload=%s sample=%s",
                payload,
                results[0] if results else None,
            )
        return normalized

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = datetime.now(timezone.utc)
                for entry in list(self._schedule_entries.values()):
                    local_now = now.astimezone(ZoneInfo(entry.timezone))
                    if not entry.schedule.is_active_at(local_now):
                        continue
                    trading_date = self._resolve_trading_date(now, {"timezone": entry.timezone})
                    last_run = self._last_run_dates.get(entry.strategy_id)
                    if last_run == trading_date:
                        continue
                    try:
                        await self.run_screener(entry.strategy_id)
                    except Exception:
                        LOGGER.exception(
                            "Scheduled screener run failed for strategy %s",
                            entry.strategy_id,
                        )
                        continue
                    self._last_run_dates[entry.strategy_id] = trading_date
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Screener scheduler loop failed")
            await asyncio.sleep(60)

    async def _price_update_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = datetime.now(timezone.utc)
                trading_date = self._resolve_trading_date(now, {})
                if self._market_closed(now, trading_date):
                    await self.update_prices(trading_date)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Screener price update loop failed")
            await asyncio.sleep(300)

    def _resolve_trading_date(
        self, moment: datetime, schedule_payload: Mapping[str, Any]
    ) -> date:
        timezone_name = schedule_payload.get("timezone") or self._market_timezone
        local = moment.astimezone(ZoneInfo(str(timezone_name)))
        if local.weekday() >= 5:
            return self._next_business_day(local.date())
        if local.time() < _MARKET_OPEN_TIME:
            return local.date()
        return self._next_business_day(local.date())

    def _market_closed(self, moment: datetime, trading_date: date) -> bool:
        local = moment.astimezone(ZoneInfo(self._market_timezone))
        if local.date() < trading_date:
            return False
        if local.date() > trading_date:
            return True
        return local.time() >= _MARKET_CLOSE_TIME

    def _previous_business_day(self, current: date) -> date:
        prior = current - timedelta(days=1)
        while prior.weekday() >= 5:
            prior -= timedelta(days=1)
        return prior

    def _next_business_day(self, current: date) -> date:
        nxt = current + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt

    async def _fetch_daily_prices(
        self, symbol: str, trading_date: date
    ) -> tuple[float | None, float | None] | None:
        if self._market_data_client is None:
            return None
        tzinfo = ZoneInfo(self._market_timezone)
        start_local = datetime.combine(trading_date, time.min).replace(tzinfo=tzinfo)
        end_local = start_local + timedelta(days=1)
        try:
            response = await self._market_data_client.fetch_historical(
                symbol=symbol,
                timeframe="1d",
                start=start_local,
                end=end_local,
            )
        except Exception:
            LOGGER.debug(
                "Failed to fetch historical prices for screener symbol %s",
                symbol,
                exc_info=True,
            )
            return None
        if not response.items:
            return None
        bar = response.items[-1]
        return bar.open, bar.close

    def _build_schedule(self, payload: Mapping[str, Any]) -> StrategySchedule:
        try:
            model = StrategyScheduleModel.model_validate(payload)
        except Exception:
            model = StrategyScheduleModel()
        return StrategySchedule(
            windows=[window.as_tuple() for window in model.windows],
            skip_weekends=model.skip_weekends,
            timezone=model.timezone,
        )

    async def _publish_event(self, event: str, payload: Mapping[str, Any]) -> None:
        if self._pubsub_channel is None or not self._results_channel:
            return
        message = {
            "event": event,
            "created_at": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        try:
            await self._pubsub_channel.publish(self._results_channel, message)
        except Exception:
            LOGGER.debug("Failed to publish screener event", exc_info=True)
