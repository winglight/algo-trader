"""Runtime state tracking for risk service market and position data."""

from __future__ import annotations

from ati_shared_sdk.common.options.classification import is_contract_position

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import re
from typing import Iterable, Mapping

from ati_shared_sdk.common.market_data.aggregation import aggregate_bars, normalize_interval_token
from ati_shared_sdk.common.pricing_defaults import (
    resolve_index_future_point_value,
    resolve_crypto_future_multiplier,
)
from ati_shared_sdk.common.market_data.pricing import PriceNormalizationContext, PriceNormalizer
from ati_shared_sdk.common.risk.models import extract_root_symbol


__all__ = [
    "PositionState",
    "PriceState",
    "RiskStateStore",
    "compute_unrealized_pnl",
]


@dataclass(slots=True)
class PositionState:
    """Current position snapshot maintained by the risk service."""

    symbol: str
    quantity: float
    avg_cost: float
    account: str | None = None
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    contract_id: int | None = None
    updated_at: datetime | None = None
    price_scale: float | None = None
    price_scale_source: str | None = None
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None
    daily_atr: float | None = None
    session_progress: float | None = None


@dataclass(slots=True)
class PriceState:
    """Latest real-time price information for a symbol."""

    symbol: str
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None
    open: float | None = None
    average_volume: float | None = None
    high: float | None = None
    low: float | None = None
    session_high: float | None = None
    session_low: float | None = None
    mid_price: float | None = None
    spread: float | None = None
    volume: float | None = None
    timestamp: datetime | None = None
    bar_timestamp: datetime | None = None
    bar_start_timestamp: datetime | None = None
    bar_end_timestamp: datetime | None = None
    latest_price: float | None = None
    latest_price_source: str | None = None
    local_symbol: str | None = None
    contract_id: int | None = None
    account_price: float | None = None
    account_timestamp: datetime | None = None
    price_scale: float | None = None
    price_scale_source: str | None = None
    daily_atr: float | None = None
    session_progress: float | None = None
    timeframe: str | None = None
    is_bar_close: bool = False

    def best_price(self) -> float | None:
        """Return the most suitable price for risk calculations."""

        return self.latest_price if self.latest_price is not None else self.best_ticker_price()

    def best_ticker_price(self) -> float | None:
        """Return the best price sourced from ticker updates only."""

        for value in (self.last, self.mid_price, self.bid, self.ask, self.close):
            if value is not None:
                return value
        return None

    def best_ticker_price_if_fresh(
        self,
        *,
        now: datetime,
        stale_seconds: float | None,
    ) -> float | None:
        ticker_price = self.best_ticker_price()
        if ticker_price is None:
            return None
        if not _is_fresh_timestamp(self.timestamp, now, stale_seconds):
            return None
        return ticker_price

    def best_latest_price_if_fresh(
        self,
        *,
        now: datetime,
        stale_seconds: float | None,
    ) -> float | None:
        latest_price = self.best_price()
        if latest_price is None:
            return None
        if not _is_fresh_timestamp(self.timestamp, now, stale_seconds):
            return None
        return latest_price

    def best_price_with_fallback(
        self,
        *,
        now: datetime,
        ticker_stale_seconds: float | None,
        account_stale_seconds: float | None,
    ) -> float | None:
        ticker_price = self.best_price()
        ticker_ts = self.timestamp
        account_price = self.account_price
        account_ts = self.account_timestamp
        ticker_fresh = _is_fresh_timestamp(ticker_ts, now, ticker_stale_seconds)
        account_fresh = _is_fresh_timestamp(account_ts, now, account_stale_seconds)
        if ticker_fresh and account_fresh:
            if ticker_ts is not None and account_ts is not None:
                return account_price if account_ts > ticker_ts else ticker_price
            if ticker_price is not None:
                return ticker_price
            return account_price
        if ticker_fresh and ticker_price is not None:
            return ticker_price
        if account_fresh and account_price is not None:
            return account_price
        if ticker_ts is not None or account_ts is not None:
            if ticker_ts is None:
                return account_price
            if account_ts is None:
                return ticker_price
            return account_price if account_ts > ticker_ts else ticker_price
        return ticker_price or account_price

    def best_live_price(
        self,
        *,
        now: datetime,
        ticker_stale_seconds: float | None,
        account_stale_seconds: float | None,
    ) -> float | None:
        return self.best_live_price_with_source(
            now=now,
            ticker_stale_seconds=ticker_stale_seconds,
            account_stale_seconds=account_stale_seconds,
        )[0]

    def best_live_price_with_source(
        self,
        *,
        now: datetime,
        ticker_stale_seconds: float | None,
        account_stale_seconds: float | None,
    ) -> tuple[float | None, str | None]:
        """Select a fresh price together with the owner of its event clock."""
        ticker_price = self.best_price()
        ticker_ts = self.timestamp
        account_price = self.account_price
        account_ts = self.account_timestamp
        ticker_fresh = (
            ticker_price is not None
            and _is_fresh_timestamp(ticker_ts, now, ticker_stale_seconds)
        )
        account_fresh = (
            account_price is not None
            and _is_fresh_timestamp(account_ts, now, account_stale_seconds)
        )
        if ticker_fresh and account_fresh:
            if ticker_ts is not None and account_ts is not None:
                return (account_price, "account") if account_ts > ticker_ts else (ticker_price, "ticker")
            return (ticker_price, "ticker") if ticker_price is not None else (account_price, "account")
        if ticker_fresh:
            return ticker_price, "ticker"
        if account_fresh:
            return account_price, "account"
        return None, None

    def risk_market_context_fields(self, source: str | None, *, price_factor: float = 1.0) -> dict[str, object]:
        """Keep the selected price's clock and completed-bar metadata atomic."""
        completed_bar = source == "ticker" and self.is_bar_close

        def bar_price(value: float | None) -> float | None:
            return value * price_factor if completed_bar and value is not None else None

        return {
            "market_timestamp": (self.account_timestamp if source == "account" else
                (self.bar_end_timestamp or self.bar_timestamp or self.timestamp) if completed_bar
                else self.timestamp if source == "ticker" else None),
            "market_high": bar_price(self.high), "market_open": bar_price(self.open),
            "market_low": bar_price(self.low),
            "market_volume": self.volume if completed_bar else None,
            "market_average_volume": self.average_volume if completed_bar else None,
            "market_bar_start": self.bar_start_timestamp if completed_bar else None,
            "market_bar_end": self.bar_end_timestamp if completed_bar else None,
            "market_timeframe": self.timeframe if completed_bar else None,
            "is_bar_close": completed_bar,
            "confirmed_timeframes": (self.timeframe,) if completed_bar and self.timeframe else (),
        }


def normalize_position_market_price(
    market_price: float, *, avg_cost: float, price_scale: float | None,
) -> tuple[float, float]:
    """Apply the existing position-scale recovery equally to price and bar OHLC."""
    if price_scale is None or price_scale <= 0 or not math.isfinite(avg_cost) or not math.isfinite(market_price):
        return market_price, 1.0
    scale = float(price_scale)
    candidates = [(1.0, market_price)]
    for factor in (scale, 1.0 / scale):
        candidate = market_price * factor
        if math.isfinite(candidate):
            candidates.append((factor, candidate))
    raw_distance = abs(market_price - avg_cost)
    factor, candidate = min(candidates, key=lambda item: abs(item[1] - avg_cost))
    if factor != 1.0 and (raw_distance <= 0 or abs(candidate - avg_cost) < raw_distance * 0.5):
        return candidate, factor
    return market_price, 1.0


def compute_unrealized_pnl(
    quantity: float,
    avg_cost: float,
    market_price: float | None,
    *,
    symbol: str | None = None,
    price_scale: float | None = None,
) -> float | None:
    """Compute unrealized PnL given quantity, cost basis, and market price."""

    if market_price is None:
        return None
    multiplier = _resolve_point_value(symbol, price_scale)
    return (market_price - avg_cost) * quantity * multiplier


class RiskStateStore:
    """Thread-safe container for cached positions and prices."""

    def __init__(
        self,
        *,
        normalizer: PriceNormalizer | None = None,
        position_epsilon: float = 1e-4,
    ) -> None:
        self._lock = asyncio.Lock()
        self._normalizer = normalizer or PriceNormalizer()
        self._position_epsilon = max(position_epsilon, 0.0)
        self._positions: dict[str, PositionState] = {}
        self._positions_by_account: dict[str, dict[str, PositionState]] = {}
        self._prices: dict[str, PriceState] = {}
        self._price_symbol_index: dict[str, set[str]] = {}
        self._price_local_symbol_index: dict[str, str] = {}
        self._price_contract_index: dict[int, str] = {}
        self._bar_history: dict[
            tuple[str, str], list[dict[str, float | datetime | None]]
        ] = {}
        self._atr_values: dict[str, dict[str, float]] = {}

    async def update_positions(self, payload: Mapping[str, object]) -> tuple[PositionState, ...]:
        """Update the cached positions from an account service payload."""

        positions_field = payload.get("positions")
        if not isinstance(positions_field, Iterable):
            return tuple()
        timestamp = _parse_datetime(payload.get("updated_at"))
        envelope_account = _coerce_str(payload.get("account"))
        async with self._lock:
            updated_by_account: dict[str, dict[str, PositionState]] = {}
            for item in positions_field:
                if not isinstance(item, Mapping):
                    continue
                if is_contract_position(item):
                    # The legacy EE cache must never acquire an option lot.
                    continue
                item_account = _coerce_str(item.get("account"))
                if (
                    envelope_account is not None
                    and item_account is not None
                    and item_account != envelope_account
                ):
                    continue
                symbol = item.get("symbol")
                if not symbol:
                    continue
                quantity = _coerce_float(item.get("position"))
                avg_cost_raw = _coerce_float(item.get("avg_cost")) or 0.0
                if quantity is None or abs(quantity) < self._position_epsilon:
                    continue
                position_timestamp = _parse_datetime(item.get("updated_at")) or timestamp
                symbol_text = str(symbol)
                sec_type = _coerce_str(item.get("sec_type"))
                normalization = self._resolve_normalization_context(symbol_text, sec_type, item)
                avg_cost_value = _apply_normalization(avg_cost_raw, normalization)
                avg_cost = avg_cost_value if avg_cost_value is not None else 0.0
                position_key = _position_cache_key(
                    symbol=symbol_text,
                    local_symbol=item.get("local_symbol") or item.get("localSymbol"),
                    contract_id=_coerce_int(
                        item.get("contract_id")
                        or item.get("contractId")
                        or item.get("con_id")
                        or item.get("conId")
                    ),
                )
                account_key = item_account or envelope_account or ""
                existing_positions = self._positions_by_account.get(
                    account_key,
                    self._positions,
                )
                existing = existing_positions.get(position_key)
                daily_atr = _coerce_float(item.get("daily_atr") or item.get("dailyAtr"))
                if daily_atr is None and existing is not None:
                    daily_atr = existing.daily_atr
                state = PositionState(
                    symbol=symbol_text,
                    quantity=quantity,
                    avg_cost=avg_cost,
                    account=item_account or envelope_account,
                    sec_type=sec_type,
                    exchange=_coerce_str(item.get("exchange")),
                    currency=_coerce_str(item.get("currency")),
                    local_symbol=_normalize_local_symbol(
                        item.get("local_symbol") or item.get("localSymbol")
                    ),
                    contract_id=_coerce_int(
                        item.get("contract_id")
                        or item.get("contractId")
                        or item.get("con_id")
                        or item.get("conId")
                    ),
                    updated_at=position_timestamp,
                    price_scale=normalization.context.scale,
                    price_scale_source=normalization.context.source,
                    adx=_coerce_float(item.get("adx")),
                    atr_ratio=_coerce_float(item.get("atr_ratio")),
                    bullish_fractal_count=_coerce_int(
                        item.get("bullish_fractals") or item.get("bullishFractals")
                    ),
                    bearish_fractal_count=_coerce_int(
                        item.get("bearish_fractals") or item.get("bearishFractals")
                    ),
                    daily_atr=daily_atr,
                    session_progress=_coerce_float(
                        item.get("session_progress") or item.get("sessionProgress")
                    ),
                )
                updated_by_account.setdefault(account_key, {})[position_key] = state
            if envelope_account is None:
                # Legacy and full-snapshot payloads remain replace-all.  If
                # every row carries an account identity, preserve those
                # partitions so later per-account pushes can update one
                # account without erasing the others.
                self._positions_by_account = updated_by_account
            else:
                # Account emits one atomic positions snapshot per account.
                # An empty Perpetual snapshot must only clear Perpetual state;
                # it must not erase a preceding Spot snapshot (or vice versa).
                self._positions_by_account[envelope_account] = updated_by_account.get(
                    envelope_account,
                    {},
                )

            aggregate: dict[str, PositionState] = {}
            for account_key, account_positions in self._positions_by_account.items():
                for position_key, position in account_positions.items():
                    aggregate[f"account:{account_key}|{position_key}"] = position
            self._positions = aggregate
            return tuple(aggregate.values())

    async def update_price(self, payload: Mapping[str, object]) -> PriceState | None:
        """Update the cached price for a symbol from a market data payload."""

        if is_contract_position(payload):
            return None
        symbol = _coerce_str(payload.get("symbol"))
        if symbol is None:
            return None

        local_symbol = _normalize_local_symbol(
            payload.get("local_symbol")
            or payload.get("localSymbol")
            or payload.get("ib_local_symbol")
            or payload.get("ibLocalSymbol")
        )
        contract_id = _coerce_int(
            payload.get("contract_id")
            or payload.get("contractId")
            or payload.get("con_id")
            or payload.get("conId")
        )
        sec_type = _coerce_str(payload.get("sec_type"))
        normalization = self._resolve_normalization_context(symbol, sec_type, payload)
        incoming_daily_atr = _coerce_float(payload.get("daily_atr") or payload.get("dailyAtr"))
        metadata = payload.get("metadata")
        metadata_mapping = metadata if isinstance(metadata, Mapping) else {}
        latest_price_source = _coerce_str(
            payload.get("price_source")
            or payload.get("priceSource")
            or payload.get("latest_price_source")
            or payload.get("latestPriceSource")
        )
        timeframe = _normalize_interval_token(
            payload.get("timeframe")
            or payload.get("interval")
            or metadata_mapping.get("timeframe")
            or metadata_mapping.get("interval")
        )
        is_bar_close = (
            _coerce_bool(payload.get("is_bar_close") or payload.get("isBarClose")) is True
            or str(latest_price_source or "").lower().startswith("bar_close")
        )
        raw_high = _normalize_price(payload.get("high"), normalization)
        raw_low = _normalize_price(payload.get("low"), normalization)
        has_bar_extremes = is_bar_close
        payload_timestamp = _parse_datetime(payload.get("timestamp"))
        bar_start_timestamp = _parse_datetime(
            payload.get("bar_start")
            or payload.get("barStart")
            or payload.get("start")
            or metadata_mapping.get("bar_start")
            or metadata_mapping.get("barStart")
            or metadata_mapping.get("start")
        )
        bar_end_timestamp = _parse_datetime(
            payload.get("bar_end")
            or payload.get("barEnd")
            or payload.get("end")
            or metadata_mapping.get("bar_end")
            or metadata_mapping.get("barEnd")
            or metadata_mapping.get("end")
        )
        interval_seconds = _interval_seconds(timeframe) if timeframe else None
        if interval_seconds is not None:
            if bar_start_timestamp is None and bar_end_timestamp is not None:
                bar_start_timestamp = bar_end_timestamp - timedelta(seconds=interval_seconds)
            elif bar_end_timestamp is None and bar_start_timestamp is not None:
                bar_end_timestamp = bar_start_timestamp + timedelta(seconds=interval_seconds)
        # ``observed_at`` is the time the market-data service published the
        # envelope.  For ticker messages that is the best freshness signal,
        # but historical/bar-close snapshots can be replayed during a
        # subscription recovery with a brand-new ``observed_at``.  Treating
        # that transport timestamp as the quote timestamp makes an old bar
        # look live and can immediately stop a newly opened position.  Bar
        # payloads already carry their market timestamp, so preserve it for
        # all freshness checks.
        freshness_timestamp = (
            payload_timestamp
            if is_bar_close and payload_timestamp is not None
            else _parse_datetime(
                payload.get("observed_at")
                or payload.get("updated_at")
                or payload.get("timestamp")
            )
        )
        price = PriceState(
            symbol=symbol,
            bid=_normalize_price(payload.get("bid"), normalization),
            ask=_normalize_price(payload.get("ask"), normalization),
            last=_normalize_price(payload.get("last"), normalization),
            close=_normalize_price(payload.get("close"), normalization),
            open=_normalize_price(payload.get("open"), normalization) if has_bar_extremes else None,
            average_volume=_coerce_float(payload.get("averageVolume")),
            # IB ticker high/low are session-wide extrema.  They must never be
            # interpreted as extrema reached after the current position opened.
            high=raw_high if has_bar_extremes else None,
            low=raw_low if has_bar_extremes else None,
            session_high=None if has_bar_extremes else raw_high,
            session_low=None if has_bar_extremes else raw_low,
            mid_price=_normalize_price(payload.get("mid_price"), normalization),
            spread=_normalize_price(payload.get("spread"), normalization),
            volume=_coerce_float(payload.get("volume")),
            timestamp=freshness_timestamp,
            bar_timestamp=payload_timestamp if has_bar_extremes else None,
            bar_start_timestamp=bar_start_timestamp if has_bar_extremes else None,
            bar_end_timestamp=bar_end_timestamp if has_bar_extremes else None,
            latest_price=_normalize_price(
                payload.get("price")
                or payload.get("latest_price")
                or payload.get("latestPrice"),
                normalization,
            ),
            latest_price_source=latest_price_source,
            local_symbol=local_symbol,
            contract_id=contract_id,
            daily_atr=incoming_daily_atr,
            session_progress=_coerce_float(
                payload.get("session_progress") or payload.get("sessionProgress")
            ),
            timeframe=timeframe,
            is_bar_close=is_bar_close,
        )
        async with self._lock:
            existing = self._find_price_locked(
                symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
            )
            if price.latest_price is None:
                price.latest_price = price.best_ticker_price()
            if existing is not None:
                price.account_price = existing.account_price
                price.account_timestamp = existing.account_timestamp
            if price.daily_atr is None and existing is not None:
                price.daily_atr = existing.daily_atr
            if price.high is None and existing is not None and price.timestamp == existing.timestamp:
                price.high = existing.high
            if price.low is None and existing is not None and price.timestamp == existing.timestamp:
                price.low = existing.low
            self._upsert_price_locked(price)
        return price

    async def update_price_from_bar(
        self,
        symbol: str,
        bar: Mapping[str, object],
        *,
        timeframe: str,
    ) -> PriceState | None:
        """Update the cached price snapshot from a completed bar."""

        normalized_symbol = _coerce_str(symbol)
        interval = _normalize_interval_token(timeframe)
        if normalized_symbol is None or interval is None:
            return None
        normalization = self._resolve_normalization_context(normalized_symbol, None, bar)
        close = _normalize_price(bar.get("close"), normalization)
        high = _normalize_price(bar.get("high"), normalization)
        low = _normalize_price(bar.get("low"), normalization)
        if close is None:
            return None
        timestamp = _parse_datetime(
            bar.get("timestamp")
            or bar.get("end")
            or bar.get("datetime")
            or bar.get("time")
        )
        bar_start_timestamp = _parse_datetime(
            bar.get("start") or bar.get("bar_start") or bar.get("barStart")
        )
        bar_end_timestamp = _parse_datetime(
            bar.get("end") or bar.get("bar_end") or bar.get("barEnd")
        )
        interval_seconds = _interval_seconds(interval)
        if interval_seconds is not None:
            if bar_start_timestamp is None and bar_end_timestamp is not None:
                bar_start_timestamp = bar_end_timestamp - timedelta(seconds=interval_seconds)
            elif bar_end_timestamp is None and bar_start_timestamp is not None:
                bar_end_timestamp = bar_start_timestamp + timedelta(seconds=interval_seconds)
        price = PriceState(
            symbol=normalized_symbol,
            close=close,
            open=_normalize_price(bar.get("open"), normalization),
            average_volume=_coerce_float(bar.get("averageVolume")),
            high=high,
            low=low,
            volume=_coerce_float(bar.get("volume")),
            timestamp=timestamp or datetime.now(timezone.utc),
            bar_timestamp=timestamp,
            bar_start_timestamp=bar_start_timestamp,
            bar_end_timestamp=bar_end_timestamp,
            latest_price=close,
            latest_price_source="bar_close",
            timeframe=interval,
            is_bar_close=True,
        )
        async with self._lock:
            existing = self._find_price_locked(normalized_symbol)
            if existing is not None:
                price.local_symbol = existing.local_symbol
                price.contract_id = existing.contract_id
                price.account_price = existing.account_price
                price.account_timestamp = existing.account_timestamp
                price.daily_atr = existing.daily_atr
            self._upsert_price_locked(price)
        return price

    async def update_account_prices(
        self, payload: Mapping[str, object]
    ) -> tuple[PriceState, ...]:
        positions_field = payload.get("positions")
        if not isinstance(positions_field, Iterable):
            return tuple()
        updated_at = _parse_datetime(payload.get("updated_at"))
        if updated_at is None:
            updated_at = datetime.now(timezone.utc)
        updated: list[PriceState] = []
        async with self._lock:
            for item in positions_field:
                if not isinstance(item, Mapping):
                    continue
                if is_contract_position(item):
                    continue
                symbol = _coerce_str(item.get("symbol"))
                if symbol is None:
                    continue
                local_symbol = _normalize_local_symbol(
                    item.get("local_symbol")
                    or item.get("localSymbol")
                    or item.get("ib_local_symbol")
                    or item.get("ibLocalSymbol")
                )
                contract_id = _coerce_int(
                    item.get("contract_id")
                    or item.get("contractId")
                    or item.get("con_id")
                    or item.get("conId")
                )
                sec_type = _coerce_str(item.get("sec_type"))
                normalization = self._resolve_normalization_context(symbol, sec_type, item)
                raw_price = (
                    item.get("mark_price")
                    or item.get("markPrice")
                    or item.get("market_price")
                    or item.get("marketPrice")
                )
                account_price = _normalize_price(raw_price, normalization)
                if account_price is None:
                    continue
                account_timestamp = (
                    _parse_datetime(
                        item.get("market_price_updated_at")
                        or item.get("marketPriceUpdatedAt")
                        or item.get("mark_price_updated_at")
                        or item.get("markPriceUpdatedAt")
                    )
                    or _parse_datetime(item.get("updated_at"))
                    or updated_at
                )
                existing = self._find_price_locked(
                    symbol,
                    local_symbol=local_symbol,
                    contract_id=contract_id,
                )
                if existing is None:
                    existing = PriceState(symbol=symbol)
                merged = PriceState(
                    symbol=symbol,
                    bid=existing.bid,
                    ask=existing.ask,
                    last=existing.last,
                    close=existing.close,
                    open=existing.open,
                    average_volume=existing.average_volume,
                    mid_price=existing.mid_price,
                    spread=existing.spread,
                    volume=existing.volume,
                    timestamp=existing.timestamp,
                    bar_timestamp=existing.bar_timestamp,
                    bar_start_timestamp=existing.bar_start_timestamp,
                    bar_end_timestamp=existing.bar_end_timestamp,
                    high=existing.high,
                    low=existing.low,
                    session_high=existing.session_high,
                    session_low=existing.session_low,
                    local_symbol=local_symbol or existing.local_symbol,
                    contract_id=contract_id or existing.contract_id,
                    account_price=account_price,
                    account_timestamp=account_timestamp,
                    price_scale=existing.price_scale,
                    price_scale_source=existing.price_scale_source,
                    daily_atr=existing.daily_atr,
                    session_progress=existing.session_progress,
                    timeframe=existing.timeframe,
                    is_bar_close=existing.is_bar_close,
                    latest_price=existing.latest_price,
                    latest_price_source=existing.latest_price_source,
                )
                self._upsert_price_locked(merged)
                updated.append(merged)
        return tuple(updated)

    async def update_atr_from_bars(
        self,
        symbol: str,
        bars: Iterable[Mapping[str, object]],
        *,
        source_timeframe: str = "1d",
        target_timeframe: str | None = None,
        lookback: int = 14,
        contract_id: int | None = None,
        local_symbol: str | None = None,
    ) -> float | None:
        """Update cached ATR from bar payloads for *symbol* and return the latest value."""

        normalized_symbol = _coerce_str(symbol)
        if normalized_symbol is None:
            return None
        source_token = _normalize_interval_token(source_timeframe)
        if source_token is None:
            return None
        target_token = _normalize_interval_token(target_timeframe or source_token)
        if target_token is None:
            return None
        clean_bars: list[dict[str, float | datetime | None]] = []
        for item in bars:
            if not isinstance(item, Mapping):
                continue
            high = _coerce_float(item.get("high"))
            low = _coerce_float(item.get("low"))
            close = _coerce_float(item.get("close"))
            if not (
                high is not None
                and low is not None
                and close is not None
                and math.isfinite(high)
                and math.isfinite(low)
                and math.isfinite(close)
            ):
                continue
            clean_bars.append(
                {
                    "timestamp": _parse_datetime(item.get("timestamp") or item.get("end")),
                    "high": high,
                    "low": low,
                    "close": close,
                }
            )
        if not clean_bars:
            return None

        source_seconds = _interval_seconds(source_token)
        target_seconds = _interval_seconds(target_token)
        if source_seconds is None or target_seconds is None or target_seconds < source_seconds:
            return None
        if target_seconds % source_seconds != 0:
            return None
        sample_ratio = max(1, target_seconds // source_seconds)
        history_limit = max(2, int(lookback) * sample_ratio + sample_ratio + 2)
        identity = f"CONID:{contract_id}" if contract_id is not None else f"LOCAL:{local_symbol.upper()}" if local_symbol else ""
        history_key = (normalized_symbol + ("|" + identity if identity else ""), source_token)
        async with self._lock:
            history = list(self._bar_history.get(history_key, ()))
            for bar in clean_bars:
                timestamp = bar.get("timestamp")
                if timestamp is not None:
                    replaced = False
                    for index, existing in enumerate(history):
                        if existing.get("timestamp") == timestamp:
                            history[index] = bar
                            replaced = True
                            break
                    if not replaced:
                        history.append(bar)
                else:
                    history.append(bar)
            history.sort(
                key=lambda item: _timestamp_sort_key(item.get("timestamp"))
            )
            # A shorter-period consumer must not discard bars required by a
            # longer-period strategy sharing this same source subscription.
            limits = getattr(self, "_atr_history_limits", {})
            history_limit = limits[history_key] = max(history_limit, limits.get(history_key, 0))
            self._atr_history_limits = limits
            if len(history) > history_limit:
                history = history[-history_limit:]
            self._bar_history[history_key] = history

            candidate_bars: list[Mapping[str, float | datetime | None]]
            if target_token == source_token:
                candidate_bars = history
            else:
                aggregated = aggregate_bars(
                    history,
                    target_token,
                    symbol=normalized_symbol,
                    source_interval_seconds=source_seconds,
                )
                candidate_bars = list(aggregated.closed)

            atr_value = _calculate_atr(
                candidate_bars,
                lookback,
                interval_seconds=target_seconds,
            )
            if atr_value is None:
                return None
            symbol_aliases = {normalized_symbol}
            root_symbol = extract_root_symbol(normalized_symbol)
            if root_symbol:
                symbol_aliases.add(root_symbol)
            for alias in symbol_aliases:
                atr_bucket = dict(self._atr_values.get(alias, {}))
                token = target_token if lookback == 14 else f"{target_token}:{lookback}"
                atr_bucket[token + ("|" + identity if identity else "")] = atr_value
                self._atr_values[alias] = atr_bucket
            if target_token == "1d" and lookback == 14:
                def matches(item: PositionState | PriceState) -> bool:
                    if contract_id is not None:
                        return item.contract_id == contract_id
                    if local_symbol:
                        return str(item.local_symbol or "").upper() == local_symbol.upper()
                    return True

                for alias in symbol_aliases:
                    for key in self._price_symbol_index.get(alias, set()):
                        price = self._prices.get(key)
                        if price is not None and matches(price):
                            price.daily_atr = atr_value
                    for position in self._iter_positions_by_symbol_locked(alias):
                        if matches(position):
                            position.daily_atr = atr_value
            return atr_value

    async def update_daily_atr_from_bars(
        self,
        symbol: str,
        bars: Iterable[Mapping[str, object]],
        *,
        lookback: int = 14,
    ) -> float | None:
        """Backward-compatible wrapper for 1d ATR."""

        return await self.update_atr_from_bars(
            symbol,
            bars,
            source_timeframe="1d",
            target_timeframe="1d",
            lookback=lookback,
        )

    async def get_position(
        self,
        symbol: str,
        *,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> PositionState | None:
        async with self._lock:
            if contract_id is not None:
                direct = self._positions.get(f"conid:{int(contract_id)}")
                if direct is not None:
                    return direct
                contract_matches = [
                    position
                    for position in self._positions.values()
                    if position.contract_id == int(contract_id)
                ]
                if contract_matches:
                    return max(
                        contract_matches,
                        key=lambda item: item.updated_at
                        or datetime.min.replace(tzinfo=timezone.utc),
                    )
            normalized_local = _normalize_local_symbol(local_symbol)
            if normalized_local:
                direct = self._positions.get(f"local:{normalized_local}")
                if direct is not None:
                    return direct
                local_matches = [
                    position
                    for position in self._positions.values()
                    if position.local_symbol == normalized_local
                ]
                if local_matches:
                    return max(
                        local_matches,
                        key=lambda item: item.updated_at
                        or datetime.min.replace(tzinfo=timezone.utc),
                    )
            direct = self._positions.get(symbol)
            if direct is not None:
                return direct
            candidates = self._iter_positions_by_symbol_locked(symbol)
            if not candidates:
                return None
            return max(
                candidates,
                key=lambda item: item.updated_at or datetime.min.replace(tzinfo=timezone.utc),
            )

    async def list_positions(self) -> tuple[PositionState, ...]:
        async with self._lock:
            return tuple(self._positions.values())

    async def get_price(
        self,
        symbol: str,
        *,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> PriceState | None:
        async with self._lock:
            return self._find_price_locked(
                symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
            )

    async def list_prices(self) -> tuple[PriceState, ...]:
        async with self._lock:
            return tuple(self._prices.values())

    async def get_atr(self, symbol: str, timeframe: str, *, lookback: int = 14,
                      contract_id: int | None = None, local_symbol: str | None = None) -> float | None:
        normalized_symbol = _coerce_str(symbol)
        target_token = _normalize_interval_token(timeframe)
        if normalized_symbol is None or target_token is None:
            return None
        cache_token = target_token if lookback == 14 else f"{target_token}:{lookback}"
        identity = f"CONID:{contract_id}" if contract_id is not None else f"LOCAL:{local_symbol.upper()}" if local_symbol else ""
        if identity:
            cache_token += "|" + identity
        async with self._lock:
            bucket = self._atr_values.get(normalized_symbol, {})
            value = bucket.get(cache_token)
            if value is not None:
                return value
            root_symbol = extract_root_symbol(normalized_symbol)
            if root_symbol and root_symbol != normalized_symbol:
                return self._atr_values.get(root_symbol, {}).get(cache_token)
            return None

    async def clear(self) -> None:
        async with self._lock:
            self._positions.clear()
            self._prices.clear()
            self._price_symbol_index.clear()
            self._price_local_symbol_index.clear()
            self._price_contract_index.clear()
            self._bar_history.clear()
            self._atr_history_limits = {}
            self._atr_values.clear()

    def _resolve_normalization_context(
        self,
        symbol: str | None,
        sec_type: str | None,
        metadata: Mapping[str, object] | None,
    ) -> "_NormalizationResult":
        metadata = metadata or {}
        scale = _coerce_float(metadata.get("price_scale"))
        source = _coerce_str(metadata.get("price_scale_source"))
        apply_scale = _coerce_bool(metadata.get("legacy_price_payload")) is True
        if scale is not None:
            context = PriceNormalizationContext(
                scale=scale,
                source=source or "payload.price_scale",
            )
            return _NormalizationResult(context=context, apply_scale=apply_scale)
        context = self._normalizer.resolve(symbol, sec_type, metadata)
        if source and context.source == "default":
            context = PriceNormalizationContext(scale=context.scale, source=source)
        return _NormalizationResult(context=context, apply_scale=apply_scale)

    def _upsert_price_locked(self, price: PriceState) -> None:
        key = _price_cache_key(
            symbol=price.symbol,
            local_symbol=price.local_symbol,
            contract_id=price.contract_id,
        )
        self._prices[key] = price
        symbol_key = _coerce_str(price.symbol)
        if symbol_key is not None:
            symbol_bucket = self._price_symbol_index.setdefault(symbol_key.upper(), set())
            symbol_bucket.add(key)
        if price.local_symbol:
            self._price_local_symbol_index[price.local_symbol] = key
        if price.contract_id is not None:
            self._price_contract_index[int(price.contract_id)] = key

    def _find_price_locked(
        self,
        symbol: str,
        *,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> PriceState | None:
        if contract_id is not None:
            key = self._price_contract_index.get(int(contract_id))
            if key:
                price = self._prices.get(key)
                if price is not None:
                    return price
        normalized_local = _normalize_local_symbol(local_symbol)
        if normalized_local:
            key = self._price_local_symbol_index.get(normalized_local)
            if key:
                price = self._prices.get(key)
                if price is not None:
                    return price
        symbol_key = _coerce_str(symbol)
        if symbol_key is None:
            return None
        candidate_keys = self._price_symbol_index.get(symbol_key.upper(), set())
        latest_price: PriceState | None = None
        latest_timestamp: datetime | None = None
        for key in candidate_keys:
            candidate = self._prices.get(key)
            if candidate is None:
                continue
            candidate_ts = candidate.timestamp
            if candidate.account_timestamp is not None and (
                candidate_ts is None or candidate.account_timestamp > candidate_ts
            ):
                candidate_ts = candidate.account_timestamp
            if latest_price is None:
                latest_price = candidate
                latest_timestamp = candidate_ts
                continue
            if candidate_ts is None:
                continue
            if latest_timestamp is None or candidate_ts > latest_timestamp:
                latest_price = candidate
                latest_timestamp = candidate_ts
        return latest_price

    def _iter_positions_by_symbol_locked(self, symbol: str) -> list[PositionState]:
        symbol_key = _coerce_str(symbol)
        if symbol_key is None:
            return []
        normalized = symbol_key.upper()
        root_symbol = extract_root_symbol(normalized)
        matches: list[PositionState] = []
        for position in self._positions.values():
            candidate_symbol = _coerce_str(position.symbol)
            if candidate_symbol is None:
                continue
            candidate = candidate_symbol.upper()
            if candidate == normalized:
                matches.append(position)
                continue
            if root_symbol and extract_root_symbol(candidate) == root_symbol:
                matches.append(position)
        return matches


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_str(value: object) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _normalize_local_symbol(value: object) -> str | None:
    token = _coerce_str(value)
    if token is None:
        return None
    simplified = re.sub(r"\s+", "", token).upper()
    return simplified or None


def _price_cache_key(
    *,
    symbol: str,
    local_symbol: str | None,
    contract_id: int | None,
) -> str:
    if contract_id is not None:
        return f"conid:{int(contract_id)}"
    normalized_local = _normalize_local_symbol(local_symbol)
    if normalized_local:
        return f"local:{normalized_local}"
    symbol_key = (_coerce_str(symbol) or "").upper()
    return f"symbol:{symbol_key}"


def _position_cache_key(
    *,
    symbol: str,
    local_symbol: object | None,
    contract_id: int | None,
) -> str:
    if contract_id is not None:
        return f"conid:{int(contract_id)}"
    normalized_local = _normalize_local_symbol(local_symbol)
    if normalized_local:
        return f"local:{normalized_local}"
    symbol_key = (_coerce_str(symbol) or "").upper()
    return f"symbol:{symbol_key}"


def _parse_datetime(value: object) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _is_fresh_timestamp(
    timestamp: datetime | None, now: datetime, stale_seconds: float | None
) -> bool:
    if timestamp is None:
        return False
    if stale_seconds is None or stale_seconds <= 0:
        return True
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - timestamp).total_seconds() <= stale_seconds


@dataclass(slots=True)
class _NormalizationResult:
    context: PriceNormalizationContext
    apply_scale: bool


def _resolve_point_value(symbol: str | None, price_scale: float | None) -> float:
    # Prefer explicit contract specifications first
    point_value = resolve_index_future_point_value(symbol)
    if point_value and point_value > 0:
        return point_value
    crypto_multiplier = resolve_crypto_future_multiplier(symbol)
    if crypto_multiplier and crypto_multiplier > 0:
        return crypto_multiplier
    # Fall back to inverse of price scale if provided (legacy/index rules)
    if price_scale and price_scale > 0:
        return 1.0 / price_scale
    return 1.0


def _apply_normalization(
    value: float | None, normalization: _NormalizationResult
) -> float | None:
    if value is None:
        return None
    if normalization.apply_scale:
        return normalization.context.apply(value)
    return value


def _normalize_price(
    value: object, normalization: _NormalizationResult
) -> float | None:
    numeric = _coerce_float(value)
    if numeric is None:
        return None
    if not math.isfinite(numeric) or numeric <= 0.0:
        return None
    return _apply_normalization(numeric, normalization)


def _coerce_bool(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return None


def _calculate_atr(
    bars: Iterable[Mapping[str, float | datetime | None]],
    lookback: int,
    *,
    interval_seconds: int | None = None,
) -> float | None:
    clean: list[tuple[datetime | None, float, float, float]] = []
    for item in bars:
        timestamp = item.get("timestamp")
        high = item.get("high")
        low = item.get("low")
        close = item.get("close")
        if not (
            isinstance(high, (int, float))
            and isinstance(low, (int, float))
            and isinstance(close, (int, float))
        ):
            continue
        if not (math.isfinite(high) and math.isfinite(low) and math.isfinite(close)):
            continue
        clean.append((timestamp if isinstance(timestamp, datetime) else None, float(high), float(low), float(close)))
    if len(clean) < 2:
        return None
    window = max(1, min(int(lookback), len(clean) - 1))
    true_ranges: list[float] = []
    for index in range(1, len(clean)):
        timestamp, high, low, _close = clean[index]
        previous_timestamp, _previous_high, _previous_low, previous_close = clean[index - 1]
        gap_exceeds_interval = False
        if (
            interval_seconds is not None
            and interval_seconds > 0
            and interval_seconds < 86400
            and isinstance(timestamp, datetime)
            and isinstance(previous_timestamp, datetime)
        ):
            current_ts = timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)
            previous_ts = (
                previous_timestamp
                if previous_timestamp.tzinfo is not None
                else previous_timestamp.replace(tzinfo=timezone.utc)
            )
            gap_exceeds_interval = (current_ts - previous_ts).total_seconds() > (interval_seconds * 2)
        if gap_exceeds_interval:
            true_ranges.append(high - low)
            continue
        true_ranges.append(
            max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )
        )
    if not true_ranges:
        return None
    sample = true_ranges[-window:]
    return sum(sample) / len(sample)


def _timestamp_sort_key(value: object) -> float:
    if isinstance(value, datetime):
        try:
            return float(value.timestamp())
        except (OverflowError, OSError, ValueError):
            return float("-inf")
    return float("-inf")


def _normalize_interval_token(value: object) -> str | None:
    if value is None:
        return None
    normalized = normalize_interval_token(str(value))
    if not normalized:
        return None
    if normalized == "1mo":
        return "1mo"
    return normalized


def _interval_seconds(value: str) -> int | None:
    token = _normalize_interval_token(value)
    if token is None:
        return None
    match = re.match(r"^(?P<count>\d+)(?P<unit>m|h|d|w|mo|y)$", token)
    if match is None:
        return None
    count = int(match.group("count"))
    unit = match.group("unit")
    factor = {
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "mo": 2592000,
        "y": 31536000,
    }.get(unit)
    if factor is None or count <= 0:
        return None
    return count * factor
