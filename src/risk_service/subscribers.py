"""Background subscribers that hydrate risk state from Redis channels."""

from __future__ import annotations

from ati_shared_sdk.common.options.classification import (
    is_contract_position,
    requires_contract_accounting,
)

import asyncio
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from functools import partial
import logging
import math
from typing import Awaitable, Callable, Iterable, Mapping, Sequence

from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.risk.models import RiskRule
from .config import RiskServiceSettings
from .service import RiskService
from .state import PositionState, PriceState, RiskStateStore, compute_unrealized_pnl, normalize_position_market_price

__all__ = ["RiskDataMonitor"]

LOGGER = logging.getLogger(__name__)

_SUBSCRIPTION_RESTART_DELAY_SECONDS = 1.0
_MAX_PENDING_PRICES_PER_SYMBOL = 1024


class RiskDataMonitor:
    """Subscribe to account positions and market prices to trigger risk checks."""

    def __init__(
        self,
        settings: RiskServiceSettings,
        service: RiskService,
        pubsub: PubSubChannel,
        state_store: RiskStateStore,
        *,
        broker_event_prefix: str = "broker_runner",
    ) -> None:
        self._settings = settings
        self._service = service
        self._pubsub = pubsub
        self._state = state_store
        self._broker_event_prefix = broker_event_prefix
        self._tasks: list[asyncio.Task[None]] = []
        self._summary_task: asyncio.Task[None] | None = None
        self._summary_pending = False
        self._summary_force = False
        self._price_workers: dict[str, asyncio.Task[None]] = {}
        self._pending_prices: dict[str, deque[PriceState]] = {}
        self._overflowing_price_queues: set[str] = set()
        self._price_recovery_tasks: dict[str, asyncio.Task[None]] = {}
        self._position_refresh_task: asyncio.Task[tuple[PositionState, ...] | None] | None = None
        self._position_refresh_started_at: float | None = None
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
        orders_status_channel = _full_channel(
            self._settings.orders_channel_prefix, self._settings.orders_status_channel,
        )
        stop_channels = (
            ("stop-status", orders_status_channel, True),
            ("stop-connection", f"{self._broker_event_prefix}.connection_state", False),
            ("stop-account", f"{self._broker_event_prefix}.account_binding.changed", False),
        )
        for name, channel, orders_only in stop_channels:
            if channel:
                consumer = partial(self._consume_stop_changes, orders_only=orders_only)
                self._tasks.append(asyncio.create_task(
                    self._supervise_subscription(name, consumer, channel), name=f"risk-{name}-subscriber",
                ))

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
            except Exception:
                LOGGER.warning("Risk %s event source unavailable", name, exc_info=True)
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
        self._shutdown.set()
        tasks = [*self._tasks, *self._price_workers.values(), *self._price_recovery_tasks.values()]
        if self._summary_task is not None:
            tasks.append(self._summary_task)
        if self._position_refresh_task is not None:
            tasks.append(self._position_refresh_task)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                continue
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Risk data monitor task failed during shutdown")
        self._tasks.clear()
        self._price_workers.clear()
        self._pending_prices.clear()
        self._overflowing_price_queues.clear()
        self._price_recovery_tasks.clear()
        self._summary_task = None
        self._summary_pending = False
        self._summary_force = False
        self._position_refresh_task = None
        self._position_refresh_started_at = None

    def _request_summary_publish(self, *, force=False) -> None:
        """Coalesce UI projections without blocking or dropping source prices."""
        if self._shutdown.is_set():
            return
        self._summary_pending = True
        self._summary_force |= force
        if self._summary_task is None or self._summary_task.done():
            self._summary_task = asyncio.create_task(
                self._publish_summaries(), name="risk-monitor-summary-publisher",
            )

    async def _publish_summaries(self) -> None:
        try:
            while self._summary_pending and not self._shutdown.is_set():
                self._summary_pending = False
                force, self._summary_force = self._summary_force, False
                try:
                    # Source consumers already evaluated these positions.
                    if force:
                        await self._service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
                    else:
                        await self._service.publish_exit_summary_snapshot(evaluate_positions=False)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Risk summary publication failed; awaiting the next source event")
        finally:
            self._summary_task = None

    async def _consume_stop_changes(self, channel: str, *, orders_only: bool) -> None:
        from .strategy_positions import invalidate

        listener = await self._pubsub.listen(channel)
        try:
            # A reconnect may have missed a terminal status or account switch.
            invalidate(self._service)
            self._request_summary_publish(force=True)
            async for payload in listener:
                if not isinstance(payload, Mapping):
                    continue
                symbol = str(payload.get("symbol") or "").strip().upper()
                if orders_only and (
                    not symbol or payload.get("order_type") != "STP"
                    or not str(payload.get("rule_id") or "").endswith(":broker-stop")
                ):
                    continue
                invalidate(self._service, symbol if orders_only else None)
                self._request_summary_publish(force=True)
        finally:
            if callable(getattr(listener, "aclose", None)):
                with suppress(Exception):
                    await listener.aclose()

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
                    self._enqueue_price(price)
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

    def _enqueue_price(self, price: PriceState) -> None:
        if self._shutdown.is_set():
            return
        symbol = price.symbol
        pending = self._pending_prices.get(symbol)
        if pending is None:
            pending = self._pending_prices[symbol] = deque(maxlen=_MAX_PENDING_PRICES_PER_SYMBOL)
            self._price_workers[symbol] = asyncio.create_task(
                self._evaluate_queued_prices(symbol, pending), name=f"risk-price-evaluation:{symbol}",
            )
        if len(pending) == pending.maxlen and symbol not in self._overflowing_price_queues:
            self._overflowing_price_queues.add(symbol)
            LOGGER.error("Risk price queue saturated; dropping oldest pending quotes | symbol=%s", symbol)
        pending.append(price)

    async def _evaluate_queued_prices(self, symbol: str, pending: deque[PriceState]) -> None:
        try:
            while pending:
                price = pending.popleft()
                # Drain obsolete observations before attempting source recovery. All
                # fresh prices keep their order, including a brief stop crossing.
                if pending and price.best_latest_price_if_fresh(
                    now=datetime.now(timezone.utc), stale_seconds=self._settings.price_ticker_stale_seconds,
                ) is None:
                    continue
                try:
                    await self._evaluate_price(price)
                    self._request_summary_publish()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Risk price evaluation failed | symbol=%s", symbol)
        finally:
            self._overflowing_price_queues.discard(symbol)
            self._pending_prices.pop(symbol, None)
            self._price_workers.pop(symbol, None)

    async def _recover_market_price(self, position: PositionState) -> None:
        try:
            price = await self._service.recover_missing_live_market_price(
                position, reason="monitor_missing_live_price", restart_on_failure=False,
            )
            if price is not None and self._resolve_market_price(price) is not None:
                self._enqueue_price(price)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Risk market-price recovery failed | symbol=%s", position.symbol)
        finally:
            self._price_recovery_tasks.pop(position.symbol, None)

    def _request_position_reconfirmation(self, position: PositionState) -> None:
        stale_after = self._settings.position_snapshot_stale_seconds
        if not stale_after or position.updated_at is None:
            return
        age = (datetime.now(timezone.utc) - position.updated_at).total_seconds()
        if age < stale_after - min(stale_after / 4, 30.0):
            return
        refresh = getattr(self._service, "refresh_positions_from_account", None)
        if not callable(refresh):
            return
        now = asyncio.get_running_loop().time()
        cooldown = self._settings.position_snapshot_recovery_cooldown_seconds
        if self._position_refresh_task is not None and not self._position_refresh_task.done():
            return
        if self._position_refresh_started_at is not None and now - self._position_refresh_started_at < cooldown:
            return
        self._position_refresh_started_at = now
        self._position_refresh_task = asyncio.create_task(
            refresh(reason="monitor_position_snapshot_reconfirmation"),
            name="risk-position-reconfirmation",
        )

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
                    protection = getattr(self._service, "_position_protection", None)
                    if protection is not None:
                        protection.refresh_positions(positions)
                    notify = getattr(self._service, 'session_positions_changed', None)
                    if callable(notify):
                        notify(positions)
                    if not positions:
                        continue
                    await self._evaluate_positions(positions)
                    self._request_summary_publish()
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
                    self._request_summary_publish()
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
                        self._request_summary_publish()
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
        from .strategy_positions import invalidate
        invalidate(self._service, symbol)
        invalidate_spec = getattr(self._service, "invalidate_spec_runtime_market_snapshot", None)
        if symbol and callable(invalidate_spec):
            invalidate_spec(symbol)
        reduce_only = _coerce_bool(payload.get("reduce_only"))
        expects_open_position = (
            effect in {"OPEN", "REVERSE"}
            if effect
            else reduce_only is False
        )
        last_result = await self._service.refresh_positions_from_account(reason='orders_fill')
        if last_result is not None:
            protection = getattr(self._service, "_position_protection", None)
            if protection is not None:
                protection.refresh_positions(last_result)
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
        self._request_position_reconfirmation(position)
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
        if self._resolve_market_price(matched_price) is None:
            if position.symbol not in self._price_recovery_tasks and self._market_open_for_position(position)[0]:
                self._price_recovery_tasks[position.symbol] = asyncio.create_task(
                    self._recover_market_price(position), name=f"risk-market-price-recovery:{position.symbol}",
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
        market_price, price_source = self._resolve_market_price_with_source(price)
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
                market_price, price_source = self._resolve_market_price_with_source(price)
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
                    market_price, price_source = self._resolve_market_price_with_source(price)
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
                market_price, price_source = self._resolve_market_price_with_source(price)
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
        market_price, price_factor = normalize_position_market_price(
            market_price, avg_cost=position.avg_cost, price_scale=position.price_scale,
        )
        unrealized = compute_unrealized_pnl(
            position.quantity, position.avg_cost, market_price,
            symbol=position.symbol, price_scale=position.price_scale,
        )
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
            **(price.risk_market_context_fields(price_source, price_factor=price_factor)
               if price is not None else {}),
            unrealized_pnl=unrealized,
            atr_value=atr_value,
            adx=position.adx,
            atr_ratio=position.atr_ratio,
            bullish_fractal_count=position.bullish_fractal_count,
            bearish_fractal_count=position.bearish_fractal_count,
            daily_atr=daily_atr,
            session_progress=session_progress,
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
            await self._service.evaluate_position(context, defer_order_io=True)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Risk evaluation failed for position %s", position.symbol)

    def _resolve_market_price(self, price: PriceState | None) -> float | None:
        return self._resolve_market_price_with_source(price)[0]

    def _resolve_market_price_with_source(
        self, price: PriceState | None,
    ) -> tuple[float | None, str | None]:
        if price is None:
            return None, None
        return price.best_live_price_with_source(
            now=datetime.now(timezone.utc),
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
            atr = await self._service.update_strategy_atr_bars(
                symbol,
                bars,
                source_timeframe=interval,
                target_timeframe=target_timeframe,
                contract_id=self._service._to_int(payload.get("contract_id") or payload.get("contractId") or payload.get("con_id")),
                local_symbol=str(payload.get("local_symbol") or payload.get("localSymbol") or "") or None,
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
