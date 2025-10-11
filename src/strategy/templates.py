"""Built-in strategy templates shipped with the service."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import mean
from typing import Any, Deque, Dict, List, Mapping, Sequence

from .base import BaseStrategy

__all__ = [
    "StrategySignal",
    "DomMomentumStrategy",
    "MeanReversionStrategy",
]


@dataclass(slots=True)
class StrategySignal:
    """Simple representation of an order signal produced by a strategy."""

    side: str
    quantity: float
    reason: str
    metadata: Dict[str, Any]

    def as_dict(self) -> Dict[str, Any]:
        payload = dict(self.metadata)
        payload.update({"side": self.side, "quantity": self.quantity, "reason": self.reason})
        return payload


class StrategyTemplate(BaseStrategy):
    """Helper base class that wires default parameters for templates."""

    strategy_type: str = ""
    default_parameters: Mapping[str, Any] = {}
    parameter_definitions: Mapping[str, Mapping[str, Any]] = {}

    def __post_init__(self) -> None:
        super().__post_init__()
        self.set_parameter_definitions(self.parameter_definitions)
        for name, default in self.default_parameters.items():
            if not hasattr(self, name):
                setattr(self, name, default)

    def describe(self) -> Dict[str, Any]:  # type: ignore[override]
        base = super().describe()
        base["strategy_type"] = self.strategy_type or self.__class__.__name__
        base["parameters"] = self.describe_parameters()
        return base


class DomMomentumStrategy(StrategyTemplate):
    """DOM pressure based momentum strategy."""

    strategy_type = "dom_momentum"
    parameter_definitions = {
        "pressure_threshold": {
            "type": "float",
            "default": 150.0,
            "min": 0.0,
            "description": "Minimum DOM pressure difference to trigger trades.",
        },
        "order_quantity": {
            "type": "float",
            "default": 1.0,
            "min": 0.1,
            "description": "Base order quantity per signal.",
        },
        "cooldown_seconds": {
            "type": "int",
            "default": 5,
            "min": 0,
            "description": "Cooldown in seconds between consecutive fills.",
        },
    }
    default_parameters = {
        "pressure_threshold": 150.0,
        "order_quantity": 1.0,
        "cooldown_seconds": 5,
    }

    def __post_init__(self) -> None:
        super().__post_init__()
        self._last_signal_time: datetime | None = None
        self._signals: Deque[StrategySignal] = deque(maxlen=32)

    async def on_start(self) -> None:  # pragma: no cover - logging hook
        self.logger.info("DOM momentum strategy initialised")

    async def on_stop(self) -> None:  # pragma: no cover - logging hook
        self.logger.info("DOM momentum strategy stopped")

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        bid_pressure = float(event.get("bid_volume", 0.0))
        ask_pressure = float(event.get("ask_volume", 0.0))
        imbalance = bid_pressure - ask_pressure
        now = datetime.utcnow()

        if self._last_signal_time is not None:
            cooldown = timedelta(seconds=float(getattr(self, "cooldown_seconds", 0)))
            if now - self._last_signal_time < cooldown:
                return

        threshold = float(getattr(self, "pressure_threshold", 0.0))
        quantity = float(getattr(self, "order_quantity", 0.0))

        if abs(imbalance) < threshold or quantity <= 0:
            return

        side = "BUY" if imbalance > 0 else "SELL"
        signal = StrategySignal(
            side=side,
            quantity=quantity,
            reason="dom-pressure",
            metadata={
                "imbalance": imbalance,
                "bid_volume": bid_pressure,
                "ask_volume": ask_pressure,
            },
        )
        self._signals.append(signal)
        self._last_signal_time = now

    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        if not self._signals:
            return []
        orders: List[Mapping[str, Any]] = []
        while self._signals:
            signal = self._signals.popleft()
            orders.append(signal.as_dict())
        return orders


class MeanReversionStrategy(StrategyTemplate):
    """Simple mean reversion strategy using rolling z-score."""

    strategy_type = "mean_reversion"
    parameter_definitions = {
        "lookback": {
            "type": "int",
            "default": 20,
            "min": 3,
            "description": "Rolling window for mean and std calculations.",
        },
        "entry_zscore": {
            "type": "float",
            "default": 1.5,
            "min": 0.5,
            "description": "Z-score threshold for trade entries.",
        },
        "exit_zscore": {
            "type": "float",
            "default": 0.5,
            "min": 0.0,
            "description": "Z-score threshold for trade exits.",
        },
        "order_quantity": {
            "type": "float",
            "default": 1.0,
            "min": 0.1,
            "description": "Order quantity when entering/exiting positions.",
        },
    }
    default_parameters = {
        "lookback": 20,
        "entry_zscore": 1.5,
        "exit_zscore": 0.5,
        "order_quantity": 1.0,
    }

    def __post_init__(self) -> None:
        super().__post_init__()
        self._history: Deque[float] = deque(maxlen=int(getattr(self, "lookback", 20)))
        self._position: int = 0
        self._pending_orders: asyncio.Queue[StrategySignal] = asyncio.Queue()

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        price = float(event.get("price", 0.0))
        if price <= 0:
            return

        if self._history.maxlen != int(getattr(self, "lookback", 20)):
            self._history = deque(self._history, maxlen=int(getattr(self, "lookback", 20)))

        self._history.append(price)
        if len(self._history) < self._history.maxlen:
            return

        avg_price = mean(self._history)
        squared = [pow(item - avg_price, 2) for item in self._history]
        variance = sum(squared) / max(len(self._history) - 1, 1)
        std_dev = variance ** 0.5 if variance > 0 else 0.0
        zscore = (price - avg_price) / std_dev if std_dev else 0.0

        entry_threshold = float(getattr(self, "entry_zscore", 1.5))
        exit_threshold = float(getattr(self, "exit_zscore", 0.5))
        quantity = float(getattr(self, "order_quantity", 0.0))
        if quantity <= 0:
            return

        if self._position == 0:
            if zscore >= entry_threshold:
                await self._pending_orders.put(
                    StrategySignal(
                        side="SELL",
                        quantity=quantity,
                        reason="mean-reversion-short",
                        metadata={"zscore": zscore, "price": price},
                    )
                )
                self._position = -1
            elif zscore <= -entry_threshold:
                await self._pending_orders.put(
                    StrategySignal(
                        side="BUY",
                        quantity=quantity,
                        reason="mean-reversion-long",
                        metadata={"zscore": zscore, "price": price},
                    )
                )
                self._position = 1
        elif self._position > 0 and zscore >= -exit_threshold:
            await self._pending_orders.put(
                StrategySignal(
                    side="SELL",
                    quantity=quantity,
                    reason="mean-reversion-exit-long",
                    metadata={"zscore": zscore, "price": price},
                )
            )
            self._position = 0
        elif self._position < 0 and zscore <= exit_threshold:
            await self._pending_orders.put(
                StrategySignal(
                    side="BUY",
                    quantity=quantity,
                    reason="mean-reversion-exit-short",
                    metadata={"zscore": zscore, "price": price},
                )
            )
            self._position = 0

    async def generate_orders(self) -> Sequence[Mapping[str, Any]]:
        orders: List[Mapping[str, Any]] = []
        while not self._pending_orders.empty():
            signal = await self._pending_orders.get()
            orders.append(signal.as_dict())
        return orders
