"""Background subscribers that hydrate risk state from Redis channels."""

from __future__ import annotations

from ati_shared_sdk.common.options.classification import (
    is_contract_position,
    requires_contract_accounting,
)

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import logging
import math
from typing import Awaitable, Callable, Iterable, Mapping, Sequence

from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk.models import RiskRule
from .config import RiskServiceSettings
from .service import RiskService
from .state import PositionState, PriceState, RiskStateStore, compute_unrealized_pnl

__all__ = ["RiskDataMonitor"]

LOGGER = logging.getLogger(__name__)

_SUBSCRIPTION_RESTART_DELAY_SECONDS = 1.0


class RiskDataMonitor:
    """Subscribe to account positions and market prices to trigger risk checks."""

    def __init__(
        self,
        settings: RiskServiceSettings,
        service: RiskService,
        pubsub: PubSubChannel,
        state_store: RiskStateStore,
    ) -> None:
        self._settings = settings
        self._service = service
        self._pubsub = pubsub
        self._state = state_store
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown = asyncio.Event()
        self._missing_live_price_warnings: dict[str, tuple[datetime, str | None]] = {}

    async def start(self) -> None:
        if self._tasks:
            return
        self._shutdown.clear()
        latest_price_channel = _full_channel(
            self._settings.market_data_channel_prefix,
            self._settings.market_data_latest_price_channel
            or self._settings.market_data_ticker_channel,
        )
        if (
            latest_price_channel
            and self._settings.market_data_ticker_pattern_enabled
            and not any(char in latest_price_channel for char in ("*", "?"))
            and not latest_price_channel.endswith("-*")
        ):
            latest_price_channel = f"{latest_price_channel}-*"
        positions_channel = _full_channel(
            self._settings.account_channel_prefix,
            self._settings.account_positions_channel,
        )
        orders_fill_channel = _full_channel(
            self._settings.orders_channel_prefix,
            self._settings.orders_fill_channel,
        )
        bar_channel = _full_channel(
            self._settings.market_data_channel_prefix,
            self._settings.market_data_bar_channel,
        )
        if bar_channel and not any(char in bar_channel for char in ("*", "?")) and not bar_channel.endswith("-*"):
            bar_channel = f"{bar_channel}-*"
        LOGGER.info(
            "Starting risk data monitor subscriptions | latest_price_channel=%s bar_channel=%s positions_channel=%s orders_fill_channel=%s",
            latest_price_channel or "",
            bar_channel or "",
            positions_channel or "",
            orders_fill_channel or "",
        )
        if latest_price_channel:
            self._tasks.append(
                asyncio.create_task(
                    self._supervise_subscription(
                        "price", self._consume_prices, latest_price_channel
                    ),
                    name="risk-price-subscriber",
                )
            )
        if bar_channel:
            self._tasks.append(
                asyncio.create_task(
                    self._supervise_subscription(
                        "bar", self._consume_bars, bar_channel
                    ),
                    name="risk-bar-subscriber",
                )
            )
        if positions_channel:
            self._tasks.append(
                asyncio.create_task(
                    self._supervise_subscription(
                        "position", self._consume_positions, positions_channel
                    ),
                    name="risk-positions-subscriber",
                )
            )
        if orders_fill_channel:
            self._tasks.append(
                asyncio.create_task(
                    self._supervise_subscription(
                        "order-fill", self._consume_order_fills, orders_fill_channel
                    ),
                    name="risk-order-fills-subscriber",
                )
            )

    async def _supervise_subscription(
        self,
        name: str,
        consumer: Callable[[str], Awaitable[None]],
        channel: str,
    ) -> None:
        """Restart a Redis consumer whenever its iterator exits or raises."""

        while not self._shutdown.is_set():
            try:
                await consumer(channel)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from ati_shared_sdk.common.event_consumers import transport_failure
                if not transport_failure(exc):
                    LOGGER.exception("Risk %s subscription rejected; awaiting explicit source reconfiguration", name)
                    return
                LOGGER.warning("Risk %s event transport disconnected", name, exc_info=True)
            if self._shutdown.is_set():
                return
            LOGGER.warning(
                "Risk %s subscription stopped; reconnecting",
                name,
                extra={
                    "event": "risk.subscription.reconnecting",
                    "subscription": name,
                    "channel": channel,
                },
            )
            await asyncio.sleep(_SUBSCRIPTION_RESTART_DELAY_SECONDS)

    async def stop(self) -> None:
        if not self._tasks:
            return
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except asyncio.CancelledError:
                continue
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Risk data monitor task failed during shutdown")
        self._tasks.clear()
        self._shutdown.set()

    async def _consume_prices(self, channel: str) -> None:
        listener = None
        try:
            listener = await self._pubsub.listen(channel)
            async for payload in listener:
                try:
                    if not isinstance(payload, Mapping):
                        LOGGER.debug(
                            "Ignoring non-mapping price payload on %s: %s",
                            channel,
                            payload,
                        )
                        continue
                    try:
                        price = await self._state.update_price(payload)
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception(
                            "Failed to update price cache from %s for payload: %s",
                            channel,
                            payload,
                        )
                        continue
                    if price is None:
                        continue
                    await self._evaluate_price(price)
                    await self._service.publish_exit_summary_snapshot()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Rejected Risk event on %s; awaiting next event", channel)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - unexpected runtime failure
            LOGGER.exception("Price subscription task failed for channel %s", channel)
            raise
        finally:
            if listener is not None and callable(getattr(listener, 'aclose', None)):
                with suppress(Exception):
                    await listener.aclose()

    async def _consume_positions(self, channel: str) -> None:
        listener = None
        try:
            listener = await self._pubsub.listen(channel)
            async for payload in listener:
                try:
                    if not isinstance(payload, Mapping):
                        LOGGER.debug("Ignoring non-mapping position payload: %s", payload)
                        continue
                    flat_symbols = _extract_flat_position_symbols(payload)
                    if flat_symbols:
                        try:
                            await self._service.clear_spec_ee_state_for_flat_symbols(flat_symbols)
                            await self._service.deactivate_rules_for_symbols(flat_symbols)
                        except Exception:  # pragma: no cover - defensive logging
                            LOGGER.exception(
                                "Failed to deactivate risk rules for flat symbols: %s",
                                sorted(flat_symbols),
                            )
                    try:
                        await self._state.update_account_prices(payload)
                        positions = await self._state.update_positions(payload)
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception("Failed to update position cache for payload: %s", payload)
                        continue
                    self._service.request_market_data_refresh_for_positions(positions)
                    notify = getattr(self._service, 'session_positions_changed', None)
                    if callable(notify):
                        notify(positions)
                    if not positions:
                        continue
                    await self._evaluate_positions(positions)
                    await self._service.publish_exit_summary_snapshot()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Rejected Risk event on %s; awaiting next event", channel)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - unexpected runtime failure
            LOGGER.exception("Position subscription task failed for channel %s", channel)
            raise
        finally:
            if listener is not None and callable(getattr(listener, 'aclose', None)):
                with suppress(Exception):
                    await listener.aclose()

    async def _consume_bars(self, channel: str) -> None:
        listener = None
        try:
            listener = await self._pubsub.listen(channel)
            async for payload in listener:
                try:
                    if not isinstance(payload, Mapping):
                        LOGGER.debug("Ignoring non-mapping bar payload on %s: %s", channel, payload)
                        continue
                    symbol, interval, bars = self._extract_bar_payload(payload)
                    if not symbol or interval is None or not bars:
                        continue
                    try:
                        await self._update_daily_atr(payload)
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception(
                            "Failed to update ATR cache from %s for payload: %s",
                            channel,
                            payload,
                        )
                        continue
                    price = None
                    for bar in bars:
                        price = await self._state.update_price_from_bar(
                            symbol,
                            bar,
                            timeframe=interval,
                        )
                    if price is not None:
                        await self._evaluate_price(price)
                    else:
                        position = await self._state.get_position(symbol)
                        if position is not None:
                            await self._service.recover_missing_live_market_price(
                                position,
                                reason="bar_trigger_no_price",
                                restart_on_failure=False,
                            )
                            price = await self._state.get_price(
                                position.symbol,
                                local_symbol=position.local_symbol,
                                contract_id=position.contract_id,
                            )
                            if price is not None:
                                await self._evaluate_position(position, price)
                            else:
                                LOGGER.debug(
                                    "Skipping bar-triggered risk evaluation for %s because no live market-data price is cached",
                                    position.symbol,
                                    extra={
                                        "event": "risk.position.no_price_for_bar_trigger",
                                        "symbol": position.symbol,
                                    },
                                )
                    await self._service.publish_exit_summary_snapshot()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Rejected Risk event on %s; awaiting next event", channel)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - unexpected runtime failure
            LOGGER.exception("Bar subscription task failed for channel %s", channel)
            raise
        finally:
            if listener is not None and callable(getattr(listener, 'aclose', None)):
                with suppress(Exception):
                    await listener.aclose()

    async def _consume_order_fills(self, channel: str) -> None:
        listener = None
        try:
            listener = await self._pubsub.listen(channel)
            async for payload in listener:
                try:
                    if not isinstance(payload, Mapping):
                        LOGGER.debug("Ignoring non-mapping order fill payload on %s: %s", channel, payload)
                        continue
                    try:
                        recorded = self._service.record_order_runner_fill(payload)
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception("Failed to record order runner fill audit from %s: %s", channel, payload)
                        continue
                    if recorded:
                        await self._service.publish_exit_summary_snapshot()
                    await self._recover_positions_after_fill(payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Rejected Risk event on %s; awaiting next event", channel)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - unexpected runtime failure
            LOGGER.exception("Order fill subscription task failed for channel %s", channel)
            raise
        finally:
            if listener is not None and callable(getattr(listener, 'aclose', None)):
                with suppress(Exception):
                    await listener.aclose()

    async def _recover_positions_after_fill(self, payload: Mapping[str, object]) -> None:
        if is_contract_position(payload):
            return
        fill_delta = _coerce_float(payload.get("fill_delta"))
        if fill_delta is None or fill_delta <= 0:
            fill_delta = _coerce_float(payload.get("last_fill_quantity"))
        if fill_delta is None or fill_delta <= 0:
            return

        symbol = str(payload.get("symbol") or "").strip().upper()
        effect = str(payload.get("position_effect") or "").strip().upper()
        reduce_only = _coerce_bool(payload.get("reduce_only"))
        expects_open_position = (
            effect in {"OPEN", "REVERSE"}
            if effect
            else reduce_only is False
        )
        last_result = await self._service.refresh_positions_from_account(reason='orders_fill')
        if last_result is not None:
            matching = [position for position in last_result if not symbol or position.symbol.strip().upper() == symbol]
            if matching or not expects_open_position:
                await self._evaluate_positions(last_result)
                await self._service.publish_exit_summary_snapshot()
                return

        await self._service.publish_position_sync_alert(
            symbol=symbol or "UNKNOWN",
            reason=(
                "position_missing_after_entry_fill"
                if last_result is not None and expects_open_position
                else "account_position_refresh_failed_after_fill"
            ),
            attempts=1,
        )

    async def _evaluate_price(self, price: PriceState) -> None:
        if self._service.is_symbol_disabled(price.symbol):
            LOGGER.info(
                "Skipping risk evaluation for disabled symbol %s",
                price.symbol,
                extra={"event": "risk.symbol.disabled", "symbol": price.symbol},
            )
            return
        position = await self._state.get_position(price.symbol)
        if position is None:
            return
        matched_price = price
        if not _price_matches_position(price, position):
            LOGGER.warning(
                "Risk price/position mismatch detected; attempting cached lookup | price_symbol=%s position_symbol=%s price_local_symbol=%s position_local_symbol=%s price_contract_id=%s position_contract_id=%s",
                price.symbol,
                position.symbol,
                price.local_symbol,
                position.local_symbol,
                price.contract_id,
                position.contract_id,
            )
            matched_price = await self._state.get_price(
                position.symbol,
                local_symbol=position.local_symbol,
                contract_id=position.contract_id,
            )
        if matched_price is None or not _price_matches_position(matched_price, position):
            LOGGER.warning(
                "Skipping risk evaluation because no matching price snapshot was found | symbol=%s position_local_symbol=%s position_contract_id=%s cached_price_present=%s cached_price_local_symbol=%s cached_price_contract_id=%s",
                position.symbol,
                position.local_symbol,
                position.contract_id,
                matched_price is not None,
                matched_price.local_symbol if matched_price is not None else None,
                matched_price.contract_id if matched_price is not None else None,
            )
            return
        await self._evaluate_position(position, matched_price)

    async def _evaluate_positions(self, positions: Sequence[PositionState]) -> None:
        for position in positions:
            if abs(position.quantity) < 1e-9:
                continue
            if self._service.is_symbol_disabled(position.symbol):
                LOGGER.info(
                    "Skipping risk evaluation for disabled symbol %s",
                    position.symbol,
                    extra={"event": "risk.symbol.disabled", "symbol": position.symbol},
                )
                continue
            price = await self._state.get_price(
                position.symbol,
                local_symbol=position.local_symbol,
                contract_id=position.contract_id,
            )
            if price is None:
                await self._evaluate_position(position, None)
            else:
                await self._evaluate_position(position, price)

    async def _evaluate_position(
        self, position: PositionState, price: PriceState | None
    ) -> None:
        if requires_contract_accounting(position.sec_type):
            return
        if self._service.is_symbol_disabled(position.symbol):
            LOGGER.info(
                "Skipping risk evaluation for disabled symbol %s",
                position.symbol,
                extra={"event": "risk.symbol.disabled", "symbol": position.symbol},
            )
            return
        market_price = self._resolve_market_price(price)
        price_diagnostics = self._describe_price_diagnostics(price)
        if self._service.is_position_snapshot_stale(position) and market_price is None:
            recovered = await self._service.recover_stale_position_snapshot(
                position,
                reason="monitor_position_snapshot_stale",
            )
            if recovered is not None and not self._service.is_position_snapshot_stale(recovered):
                refreshed_price = await self._state.get_price(
                    recovered.symbol,
                    local_symbol=recovered.local_symbol,
                    contract_id=recovered.contract_id,
                )
                position = recovered
                price = refreshed_price
                market_price = self._resolve_market_price(price)
                price_diagnostics = self._describe_price_diagnostics(price)
                if market_price is not None:
                    LOGGER.info(
                        "Continuing risk evaluation after stale position recovery for %s",
                        position.symbol,
                        extra={
                            "event": "risk.position.recovery_continued",
                            "symbol": position.symbol,
                        },
                    )
                else:
                    LOGGER.info(
                        "Recovered position snapshot for %s but live market price is still unavailable",
                        position.symbol,
                        extra={
                            "event": "risk.position.recovery_no_live_price",
                            "symbol": position.symbol,
                        },
                    )
            else:
                LOGGER.warning(
                    "Skipping risk evaluation for %s; position snapshot is stale",
                    position.symbol,
                    extra={
                        "event": "risk.position.stale",
                        "symbol": position.symbol,
                        "position_updated_at": (
                            position.updated_at.isoformat() if position.updated_at else None
                        ),
                        "position_snapshot_stale_seconds": (
                            self._settings.position_snapshot_stale_seconds
                        ),
                    },
                )
                return
        if market_price is None:
            if price is None:
                recovered_price = await self._service.recover_missing_live_market_price(
                    position,
                    reason="monitor_missing_price_snapshot",
                    restart_on_failure=False,
                )
                if recovered_price is not None:
                    price = recovered_price
                    market_price = self._resolve_market_price(price)
                    price_diagnostics = self._describe_price_diagnostics(price)
                if market_price is None:
                    return
            market_open, next_open = self._market_open_for_position(position)
            if not market_open:
                LOGGER.debug(
                    "Skipping risk evaluation for %s; market is closed and no live market-data price is available",
                    position.symbol,
                    extra={
                        "event": "risk.position.market_closed_no_price",
                        "symbol": position.symbol,
                        "exchange": position.exchange,
                        "sec_type": position.sec_type,
                        "next_open_at": (
                            next_open.isoformat() if next_open is not None else None
                        ),
                    },
                )
                return
            if self._should_log_missing_live_price(position, price):
                LOGGER.warning(
                    "Risk evaluation has no live market-data price | symbol=%s avg_cost=%s quantity=%s market_data_price=%s market_data_timestamp=%s market_data_is_fresh=%s account_price=%s account_timestamp=%s account_is_fresh=%s fallback_price=%s price_local_symbol=%s position_local_symbol=%s price_contract_id=%s position_contract_id=%s",
                    position.symbol,
                    position.avg_cost,
                    position.quantity,
                    price_diagnostics["ticker_price"],
                    price_diagnostics["ticker_timestamp"],
                    price_diagnostics["ticker_is_fresh"],
                    price_diagnostics["account_price"],
                    price_diagnostics["account_timestamp"],
                    price_diagnostics["account_is_fresh"],
                    price_diagnostics["fallback_price"],
                    price.local_symbol if price is not None else None,
                    position.local_symbol,
                    price.contract_id if price is not None else None,
                    position.contract_id,
                )
            recovered_price = await self._service.recover_missing_live_market_price(
                position,
                reason="monitor_missing_live_price",
            )
            if recovered_price is not None:
                price = recovered_price
                market_price = self._resolve_market_price(price)
                price_diagnostics = self._describe_price_diagnostics(price)
                if market_price is not None:
                    LOGGER.info(
                        "Continuing risk evaluation after live price recovery for %s",
                        position.symbol,
                        extra={
                            "event": "risk.position.live_price_recovery_continued",
                            "symbol": position.symbol,
                        },
                    )
            if market_price is None:
                return
        elif LOGGER.isEnabledFor(logging.DEBUG):
            LOGGER.debug(
                "Risk price diagnostics | symbol=%s market_price=%s ticker_price=%s ticker_timestamp=%s ticker_is_fresh=%s account_price=%s account_timestamp=%s account_is_fresh=%s fallback_price=%s price_local_symbol=%s position_local_symbol=%s price_contract_id=%s position_contract_id=%s",
                position.symbol,
                market_price,
                price_diagnostics["ticker_price"],
                price_diagnostics["ticker_timestamp"],
                price_diagnostics["ticker_is_fresh"],
                price_diagnostics["account_price"],
                price_diagnostics["account_timestamp"],
                price_diagnostics["account_is_fresh"],
                price_diagnostics["fallback_price"],
                price.local_symbol if price is not None else None,
                position.local_symbol,
                price.contract_id if price is not None else None,
                position.contract_id,
            )
        unrealized = compute_unrealized_pnl(
            position.quantity,
            position.avg_cost,
            market_price,
            symbol=position.symbol,
            price_scale=position.price_scale,
        )
        atr_timeframe = self._service.active_atr_timeframe_for_symbol(position.symbol)
        atr_value = (
            await self._state.get_atr(position.symbol, atr_timeframe)
            if atr_timeframe is not None
            else None
        )
        daily_atr = await self._state.get_atr(position.symbol, "1d")
        if daily_atr is None:
            daily_atr = position.daily_atr
            if daily_atr is None and price is not None:
                daily_atr = price.daily_atr
        if (
            market_price is not None
            and position.price_scale is not None
            and position.price_scale > 0
            and math.isfinite(position.avg_cost)
            and math.isfinite(market_price)
        ):
            scale = float(position.price_scale)
            candidates = [(1.0, market_price)]
            scaled_price = market_price * scale
            if math.isfinite(scaled_price):
                candidates.append((scale, scaled_price))
            inverse_scale = 1.0 / scale if scale > 0 else None
            if inverse_scale is not None:
                inverse_price = market_price * inverse_scale
                if math.isfinite(inverse_price):
                    candidates.append((inverse_scale, inverse_price))
            raw_distance = abs(market_price - position.avg_cost)
            best_factor, best_price = min(
                candidates, key=lambda item: abs(item[1] - position.avg_cost)
            )
            best_distance = abs(best_price - position.avg_cost)
            if best_factor != 1.0 and (raw_distance <= 0 or best_distance < raw_distance * 0.5):
                market_price = best_price
        session_progress = position.session_progress
        if session_progress is None and price is not None:
            session_progress = price.session_progress
        context = PositionRiskContext(
            symbol=position.symbol,
            quantity=position.quantity,
            avg_cost=position.avg_cost,
            account=position.account,
            local_symbol=position.local_symbol,
            contract_id=position.contract_id,
            market_price=market_price,
            market_high=price.high if price is not None else None,
            market_open=price.open if price is not None else None,
            market_volume=price.volume if price is not None else None,
            market_average_volume=price.average_volume if price is not None else None,
            market_low=price.low if price is not None else None,
            market_timestamp=(price.bar_timestamp or price.timestamp) if price is not None else None,
            market_bar_start=price.bar_start_timestamp if price is not None else None,
            market_bar_end=price.bar_end_timestamp if price is not None else None,
            unrealized_pnl=unrealized,
            atr_value=atr_value,
            adx=position.adx,
            atr_ratio=position.atr_ratio,
            bullish_fractal_count=position.bullish_fractal_count,
            bearish_fractal_count=position.bearish_fractal_count,
            daily_atr=daily_atr,
            session_progress=session_progress,
            market_timeframe=price.timeframe if price is not None else None,
            is_bar_close=price.is_bar_close if price is not None else False,
            confirmed_timeframes=(
                (price.timeframe,)
                if price is not None and price.is_bar_close and price.timeframe
                else ()
            ),
        )
        if market_price is not None:
            spread_value = None
            try:
                spread_value = float(market_price) - float(position.avg_cost)
            except Exception:
                spread_value = None
            LOGGER.info(
                "Position context ready | symbol=%s market_price=%s avg_cost=%s spread=%s price_scale=%s position_found=%s price_found=%s",
                position.symbol,
                market_price,
                position.avg_cost,
                spread_value,
                position.price_scale,
                position is not None,
                price is not None,
            )
        try:
            self._service.request_spec_position_management_refresh(position)
            await self._service.evaluate_position(context)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Risk evaluation failed for position %s", position.symbol)

    def _resolve_market_price(self, price: PriceState | None) -> float | None:
        if price is None:
            return None
        now = datetime.now(timezone.utc)
        return price.best_live_price(
            now=now,
            ticker_stale_seconds=self._settings.price_ticker_stale_seconds,
            account_stale_seconds=self._settings.price_account_stale_seconds,
        )

    def _market_open_for_position(
        self,
        position: PositionState,
    ) -> tuple[bool, datetime | None]:
        now = datetime.now(timezone.utc)
        if is_market_open(
            now,
            symbol=position.symbol,
            exchange=position.exchange,
            sec_type=position.sec_type,
        ):
            return True, None
        return (
            False,
            next_market_open(
                now,
                symbol=position.symbol,
                exchange=position.exchange,
                sec_type=position.sec_type,
            ),
        )

    def _describe_price_diagnostics(
        self,
        price: PriceState | None,
    ) -> dict[str, object]:
        if price is None:
            return {
                "ticker_price": None,
                "ticker_timestamp": None,
                "ticker_is_fresh": False,
                "account_price": None,
                "account_timestamp": None,
                "account_is_fresh": False,
                "fallback_price": None,
            }
        now = datetime.now(timezone.utc)
        ticker_price = price.best_ticker_price()
        ticker_is_fresh = _is_fresh_timestamp(
            price.timestamp,
            now,
            self._settings.price_ticker_stale_seconds,
        )
        account_price = price.account_price
        account_is_fresh = _is_fresh_timestamp(
            price.account_timestamp,
            now,
            self._settings.price_account_stale_seconds,
        )
        fallback_price = price.best_price_with_fallback(
            now=now,
            ticker_stale_seconds=self._settings.price_ticker_stale_seconds,
            account_stale_seconds=self._settings.price_account_stale_seconds,
        )
        return {
            "ticker_price": ticker_price,
            "ticker_timestamp": (
                price.timestamp.isoformat() if price.timestamp is not None else None
            ),
            "ticker_is_fresh": ticker_is_fresh,
            "account_price": account_price,
            "account_timestamp": (
                price.account_timestamp.isoformat()
                if price.account_timestamp is not None
                else None
            ),
            "account_is_fresh": account_is_fresh,
            "fallback_price": fallback_price,
        }

    def _should_log_missing_live_price(
        self,
        position: PositionState,
        price: PriceState | None,
    ) -> bool:
        now = datetime.now(timezone.utc)
        price_timestamp = price.timestamp.isoformat() if price and price.timestamp else None
        key = "|".join(
            (
                position.symbol,
                position.local_symbol or "",
                str(position.contract_id or ""),
            )
        )
        last = self._missing_live_price_warnings.get(key)
        if last is None:
            self._missing_live_price_warnings[key] = (now, price_timestamp)
            return True
        last_logged_at, last_price_timestamp = last
        should_log = (
            price_timestamp != last_price_timestamp
            or (now - last_logged_at).total_seconds() >= 60.0
        )
        if should_log:
            self._missing_live_price_warnings[key] = (now, price_timestamp)
        return should_log

    async def wait_stopped(self) -> None:
        await self._shutdown.wait()

    def tracked_rules(self) -> Sequence[RiskRule]:
        """Expose currently managed rules for diagnostics."""

        return self._service.engine.list_rules()

    async def _update_daily_atr(self, payload: Mapping[str, object]) -> str | None:
        interval = _normalize_interval_token(
            payload.get("timeframe")
            or payload.get("interval")
            or payload.get("bar_timeframe")
            or payload.get("bar_interval")
        )
        symbol = str(payload.get("symbol") or "").strip().upper()
        if not symbol or interval is None:
            return None
        bars: list[Mapping[str, object]] = []
        single_bar = payload.get("bar")
        if isinstance(single_bar, Mapping):
            bars.append(single_bar)
        bar_items = payload.get("bars")
        if isinstance(bar_items, Iterable) and not isinstance(bar_items, (str, bytes)):
            for item in bar_items:
                if isinstance(item, Mapping):
                    bars.append(item)
        if not bars:
            return None
        target_timeframes = self._service.atr_targets_for_symbol_and_source(symbol, interval)
        if interval == "1d":
            target_timeframes = tuple(sorted(set(target_timeframes) | {"1d"}))
        if not target_timeframes:
            return None
        updated = False
        for target_timeframe in target_timeframes:
            atr = await self._state.update_atr_from_bars(
                symbol,
                bars,
                source_timeframe=interval,
                target_timeframe=target_timeframe,
            )
            if atr is None:
                atr = await self._service.seed_atr(symbol=symbol, timeframe=target_timeframe)
            if atr is not None:
                updated = True
        if not updated:
            return None
        return symbol

    def _extract_bar_payload(
        self,
        payload: Mapping[str, object],
    ) -> tuple[str | None, str | None, list[Mapping[str, object]]]:
        interval = _normalize_interval_token(
            payload.get("timeframe")
            or payload.get("interval")
            or payload.get("bar_timeframe")
            or payload.get("bar_interval")
        )
        symbol = str(payload.get("symbol") or "").strip().upper()
        bars: list[Mapping[str, object]] = []
        single_bar = payload.get("bar")
        if isinstance(single_bar, Mapping):
            bars.append(single_bar)
        bar_items = payload.get("bars")
        if isinstance(bar_items, Iterable) and not isinstance(bar_items, (str, bytes)):
            for item in bar_items:
                if isinstance(item, Mapping):
                    bars.append(item)
        return symbol or None, interval, bars


def _full_channel(prefix: str, name: str) -> str:
    return f"{prefix or ''}{name}" if name else ""


def _extract_flat_position_symbols(payload: Mapping[str, object]) -> set[str]:
    positions = payload.get("positions")
    if not isinstance(positions, Iterable):
        return set()
    flat: set[str] = set()
    for item in positions:
        if not isinstance(item, Mapping):
            continue
        if is_contract_position(item):
            continue
        symbol = item.get("symbol")
        if not symbol:
            continue
        quantity = item.get("position")
        try:
            quantity_value = float(quantity)
        except (TypeError, ValueError):
            continue
        if abs(quantity_value) < 1e-9:
            flat.add(str(symbol))
    return flat


def _normalize_interval_token(value: object) -> str | None:
    if value is None:
        return None
    token = str(value).strip().lower()
    if not token:
        return None
    if token.startswith("bar_"):
        token = token[4:]
    if token == "1mo":
        return "1mo"
    return token


def _coerce_float(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _coerce_bool(value: object) -> bool | None:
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


def _price_matches_position(price: PriceState, position: PositionState) -> bool:
    if position.contract_id is not None and price.contract_id is not None:
        return int(position.contract_id) == int(price.contract_id)
    if position.local_symbol and price.local_symbol:
        return _normalize_local_symbol(position.local_symbol) == _normalize_local_symbol(
            price.local_symbol
        )
    if position.contract_id is not None and price.contract_id is None:
        return False
    if position.local_symbol and not price.local_symbol:
        return False
    return True


def _normalize_local_symbol(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip().upper().replace(" ", "")
    return token or None


def _is_fresh_timestamp(
    timestamp: datetime | None,
    now: datetime,
    stale_seconds: float | None,
) -> bool:
    if timestamp is None:
        return False
    if stale_seconds is None:
        return True
    return (now - timestamp).total_seconds() <= stale_seconds
