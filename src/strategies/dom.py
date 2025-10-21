"""Depth-of-market subscription helpers for strategies."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, ClassVar, Mapping

from src.strategy.base import BaseStrategy, StrategyError
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategy.types import StrategyIdentifier

try:  # pragma: no cover - optional typing dependency
    from src.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover - fallback when redis client unavailable
    PubSubChannel = Any  # type: ignore[misc, assignment]


_Dispatcher = Callable[[Mapping[str, Any]], Awaitable[None]]


def _coerce_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0.0


@dataclass
class DOMSubscriptionStrategy(BaseStrategy):
    """Base strategy that subscribes to Redis DOM snapshots and emits events."""

    symbol: str = ""
    subscription_id: str | None = None
    dom_channel: str = "market.dom"
    redis_channel_prefix: str | None = None

    strategy_type: ClassVar[str] = "DOMSubscriptionStrategy"
    parameter_definitions: ClassVar[Mapping[str, Mapping[str, Any]]] = {
        "symbol": {
            "type": "str",
            "allow_null": True,
            "default": "",
            "description": "Symbol used when filtering incoming DOM snapshots.",
        },
        "subscription_id": {
            "type": "str",
            "allow_null": True,
            "default": None,
            "description": "Explicit subscription identifier for DOM snapshots.",
        },
        "dom_channel": {
            "type": "str",
            "default": "market.dom",
            "description": "Redis channel used to consume DOM snapshot updates.",
        },
        "redis_channel_prefix": {
            "type": "str",
            "allow_null": True,
            "default": "",
            "description": "Optional prefix applied to the configured DOM channel.",
        },
    }
    default_parameters: ClassVar[Mapping[str, Any]] = {
        "symbol": "",
        "subscription_id": None,
        "dom_channel": "market.dom",
        "redis_channel_prefix": "",
    }

    _pubsub: PubSubChannel | None = field(default=None, init=False, repr=False)
    _dispatch_event: _Dispatcher | None = field(default=None, init=False, repr=False)
    _listener_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _latest_snapshot: Mapping[str, Any] | None = field(
        default=None, init=False, repr=False
    )
    runtime_telemetry: DomRuntimeTelemetryService | None = field(
        default=None, init=False, repr=False
    )
    _last_runtime_status: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self.set_parameter_definitions(self.parameter_definitions)
        for name, default in self.default_parameters.items():
            current = getattr(self, name, None)
            if current in {None, ""} and default not in {None, ""}:
                setattr(self, name, default)
        if self.symbol:
            self.symbol = self.symbol.upper()
        if not self.subscription_id and self.symbol:
            self.subscription_id = self.symbol

    # ------------------------------------------------------------------
    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        if name == "symbol":
            if value is None:
                return ""
            if isinstance(value, str):
                return value.strip().upper()
            return str(value).upper()
        return super()._normalise_parameter_value(name, value)

    # ------------------------------------------------------------------
    def set_dependencies(
        self,
        *,
        pubsub: PubSubChannel | None = None,
        event_dispatcher: Callable[[str, Mapping[str, Any]], Awaitable[None]] | None = None,
        runtime_telemetry: DomRuntimeTelemetryService | None = None,
        **dependencies: Any,
    ) -> None:
        """Inject Redis pubsub and event dispatcher dependencies."""

        super().set_dependencies(**dependencies)
        if pubsub is not None:
            self._pubsub = pubsub
        if event_dispatcher is not None:
            async def _dispatch(payload: Mapping[str, Any]) -> None:
                result = event_dispatcher(self.name, payload)
                if asyncio.iscoroutine(result):
                    await result
            self._dispatch_event = _dispatch
        if runtime_telemetry is not None:
            self.runtime_telemetry = runtime_telemetry

    # ------------------------------------------------------------------
    def start(self) -> bool:
        if not self.symbol and not self.subscription_id:
            message = "DOM subscription requires a symbol or subscription_id"
            self.logger.warning(message)
            raise StrategyError(message)
        started = super().start()
        if not started:
            return False
        if self._dispatch_event is None or self._pubsub is None:
            super().stop()
            message = (
                "DOM subscription requires Redis pubsub and event dispatcher dependencies"
            )
            self.logger.warning(message)
            raise StrategyError(message)
        self._telemetry_start_session()
        loop = asyncio.get_running_loop()
        self._listener_task = loop.create_task(
            self._run_listener(), name=f"{self.name}-dom-listener"
        )
        return True

    # ------------------------------------------------------------------
    def stop(self) -> bool:
        stopped = super().stop()
        if stopped:
            self._cancel_listener()
            self._telemetry_stop_session("DOM subscription stopped")
        return stopped

    # ------------------------------------------------------------------
    def _cancel_listener(self) -> None:
        task = self._listener_task
        if task is None:
            return
        task.cancel()
        self._listener_task = None

    # ------------------------------------------------------------------
    async def _run_listener(self) -> None:
        assert self._pubsub is not None
        dispatcher = self._dispatch_event
        if dispatcher is None:
            return
        channel = self._resolve_channel(self.dom_channel)
        try:
            stream = await self._pubsub.listen(channel)
            async for message in stream:
                if not self.active:
                    break
                if not isinstance(message, Mapping):
                    continue
                if not self._accept_snapshot(message):
                    continue
                snapshot = dict(message)
                self._telemetry_record_snapshot(snapshot)
                self._latest_snapshot = snapshot
                event = self._build_dom_event(snapshot)
                try:
                    await dispatcher(event)
                except Exception:  # pragma: no cover - downstream errors
                    self.logger.exception("DOM event dispatch failed")
                    self._telemetry_log(
                        "DOM event dispatch failed",
                        level="ERROR",
                        tone="negative",
                    )
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - runtime listener failure
            self.logger.exception("DOM listener crashed")
            self._telemetry_log(
                "DOM listener crashed",
                level="ERROR",
                tone="negative",
            )
        finally:
            self._listener_task = None
            self._telemetry_log(
                "DOM listener stopped",
                level="INFO",
                tone="neutral",
            )

    # ------------------------------------------------------------------
    def _resolve_channel(self, name: str) -> str:
        prefix = (self.redis_channel_prefix or "").strip()
        base_channel = f"{prefix}{name}" if prefix else name
        if any(token in base_channel for token in ("*", "?")):
            return base_channel
        identifier = (self.subscription_id or self.symbol or "").strip()
        if identifier:
            suffix = identifier.upper()
            if base_channel.upper().endswith(f"-{suffix}"):
                return base_channel
            if base_channel.endswith("-"):
                return f"{base_channel}{suffix}"
            return f"{base_channel}-{suffix}"
        if base_channel.endswith("-"):
            return f"{base_channel}*"
        return f"{base_channel}-*"

    # ------------------------------------------------------------------
    def _accept_snapshot(self, snapshot: Mapping[str, Any]) -> bool:
        target_id = (self.subscription_id or "").strip()
        if not target_id:
            return True
        candidate = str(snapshot.get("subscription_id", "")).strip()
        if candidate:
            return candidate == target_id
        symbol = str(snapshot.get("symbol", "")).strip().upper()
        return bool(symbol) and symbol == (self.symbol or "").upper()

    # ------------------------------------------------------------------
    def _build_dom_event(self, snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
        bids = snapshot.get("bids") or []
        asks = snapshot.get("asks") or []
        bid_volume = sum(_coerce_float(level.get("size")) for level in bids)
        ask_volume = sum(_coerce_float(level.get("size")) for level in asks)
        event = {
            "type": "dom",
            "symbol": snapshot.get("symbol") or self.symbol,
            "subscription_id": snapshot.get("subscription_id")
            or self.subscription_id,
            "timestamp": snapshot.get("timestamp"),
            "bid_volume": bid_volume,
            "ask_volume": ask_volume,
            "mid_price": snapshot.get("mid_price"),
            "spread": snapshot.get("spread"),
            "best_bid": snapshot.get("best_bid"),
            "best_ask": snapshot.get("best_ask"),
            "depth": snapshot.get("depth"),
            "total_bid_size": snapshot.get("total_bid_size", bid_volume),
            "total_ask_size": snapshot.get("total_ask_size", ask_volume),
            "snapshot": snapshot,
        }
        return event

    # ------------------------------------------------------------------
    def latest_snapshot(self) -> Mapping[str, Any] | None:
        snapshot = self._latest_snapshot
        if snapshot is None:
            return None
        return dict(snapshot)

    # ------------------------------------------------------------------
    def _telemetry(self) -> DomRuntimeTelemetryService | None:
        return self.runtime_telemetry

    def _telemetry_strategy_id(self) -> StrategyIdentifier:
        identifier = getattr(self, "identifier", None)
        return identifier if identifier is not None else self.name

    def _telemetry_start_session(self) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        try:
            telemetry.start_session(
                self._telemetry_strategy_id(),
                subscription_id=self.subscription_id,
                symbol=self.symbol or None,
            )
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to start telemetry session")

    def _telemetry_stop_session(self, reason: str | None = None) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        try:
            telemetry.stop_session(self._telemetry_strategy_id(), reason=reason)
        except KeyError:
            return
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to stop telemetry session")

    def _telemetry_record_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        timestamp = self._parse_timestamp(snapshot.get("timestamp"))
        subscription_id = snapshot.get("subscription_id") or self.subscription_id
        symbol = snapshot.get("symbol") or self.symbol or None
        if subscription_id is not None:
            subscription_id = str(subscription_id)
        if symbol is not None:
            symbol = str(symbol)
        try:
            telemetry.record_dom_snapshot(
                self._telemetry_strategy_id(),
                timestamp=timestamp,
                subscription_id=subscription_id,
                symbol=symbol,
            )
        except KeyError:
            return
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to record DOM snapshot telemetry")

    def _telemetry_log(
        self,
        message: str,
        *,
        level: str = "INFO",
        tone: str = "neutral",
        deduplicate: bool = True,
    ) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        if deduplicate and message == self._last_runtime_status:
            return
        try:
            telemetry.log_event(
                self._telemetry_strategy_id(), message, level=level, tone=tone
            )
            if deduplicate:
                self._last_runtime_status = message
            else:
                self._last_runtime_status = None
        except KeyError:
            return
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to log telemetry event")

    @staticmethod
    def _parse_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        return None
