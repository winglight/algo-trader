"""Data structures shared across the risk engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Mapping, Sequence

from ..orders.models import OrderSide

__all__ = [
    "PositionLimit",
    "LossLimit",
    "TrailingStopConfig",
    "AtrTrailingConfig",
    "RiskRule",
    "RiskEventLevel",
    "RiskActionType",
    "RiskAction",
    "RiskEvent",
]


@dataclass(slots=True, frozen=True)
class PositionLimit:
    """Constraints applied to net/long/short exposures."""

    max_net: float | None = None
    max_long: float | None = None
    max_short: float | None = None


@dataclass(slots=True, frozen=True)
class LossLimit:
    """Loss guard rails expressed in absolute and percentage form."""

    max_unrealized: float | None = None
    max_unrealized_pct: float | None = None


@dataclass(slots=True, frozen=True)
class TrailingStopConfig:
    """Configuration for dynamic trailing stops."""

    price_distance: float | None = None
    percent: float | None = None
    atr_multiplier: float | None = None


@dataclass(slots=True, frozen=True)
class AtrTrailingConfig:
    """Configuration blob for ATR sourced trailing logic."""

    multiplier: float | None = None
    take_profit_multiplier: float | None = None
    lookback: int | None = None
    bar_minutes: int | None = None
    stream_interval: int | None = None
    update_throttle: float | None = None
    delta_threshold: float | None = None


@dataclass(slots=True, frozen=True)
class RiskRule:
    """Declarative risk constraint applied to one or multiple symbols."""

    uid: str
    symbol: str | None
    enabled: bool = True
    position_limit: PositionLimit | None = None
    loss_limit: LossLimit | None = None
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    max_loss_percent: float | None = None
    max_time_span: int | None = None
    trailing_stop: TrailingStopConfig | None = None
    auto_trailing: bool = False
    atr_params: Mapping[str, Any] | AtrTrailingConfig | None = None
    rule_type: str = "fixed"
    notes: str | None = None
    db_id: int | None = None

    def matches(self, symbol: str) -> bool:
        return self.symbol in (None, symbol)

    @property
    def rule_id(self) -> str:  # pragma: no cover - compatibility shim
        """Alias retained for backward compatibility with legacy naming."""

        return self.uid


class RiskEventLevel(str, Enum):
    """Severity levels emitted by the risk engine."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class RiskActionType(str, Enum):
    """Machine-readable actions recommended to downstream systems."""

    ALERT = "alert"
    BLOCK_ORDER = "block_order"
    REDUCE_POSITION = "reduce_position"
    CLOSE_POSITION = "close_position"


@dataclass(slots=True, frozen=True)
class RiskAction:
    """Recommended follow-up when a rule fires."""

    action: RiskActionType
    symbol: str
    side: OrderSide | None = None
    quantity: float | None = None
    description: str | None = None


@dataclass(slots=True, frozen=True)
class RiskEvent:
    """Structured risk event produced after evaluation."""

    rule_uid: str
    symbol: str
    message: str
    level: RiskEventLevel
    created_at: datetime
    metrics: Mapping[str, float | int | str | None] | None = None
    actions: Sequence[RiskAction] = ()

    @property
    def rule_id(self) -> str:  # pragma: no cover - compatibility shim
        """Alias retained for components that still expect ``rule_id``."""

        return self.rule_uid

    @property
    def uid(self) -> str:  # pragma: no cover - convenience alias
        """Canonical accessor mirroring :class:`RiskRule` identifiers."""

        return self.rule_uid
