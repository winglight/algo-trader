"""Data structures shared across the risk engine."""

from __future__ import annotations

from dataclasses import dataclass
import re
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
    "extract_root_symbol",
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

    id: str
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
    atr_day_percentage: float | None = None
    session_decay: float | None = None
    rule_type: str = "fixed"
    notes: str | None = None
    min_adx: float | None = None
    max_adx: float | None = None
    min_atr_ratio: float | None = None
    max_atr_ratio: float | None = None
    max_bullish_fractals: int | None = None
    max_bearish_fractals: int | None = None
    db_id: int | None = None

    def matches(self, symbol: str) -> bool:
        return self.symbol in (None, symbol)

    @property
    def rule_id(self) -> str:
        """Backward-compatible alias for :attr:`id`."""

        return self.id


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

    rule_id: str
    symbol: str
    message: str
    level: RiskEventLevel
    created_at: datetime
    metrics: Mapping[str, float | int | str | None] | None = None
    actions: Sequence[RiskAction] = ()

    @property
    def id(self) -> str:
        """Stable identifier derived from the rule and creation time."""

        return f"{self.rule_id}:{self.created_at.isoformat()}"
def extract_root_symbol(symbol: str) -> str:
    base = (symbol or "").strip().upper()
    if not base:
        return base
    if re.fullmatch(r"[A-Z]+", base):
        return base
    root = re.sub(r"[FGHJKMNQUVXZ]\d{2}$", "", base)
    root = re.sub(r"\d+.*$", "", root)
    return root or base
