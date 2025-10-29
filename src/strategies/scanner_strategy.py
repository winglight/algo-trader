"""High demand / low supply scanner strategy template."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any, ClassVar, Mapping

from src.strategy.scanner.models import (
    ScannerScheduleConfig,
    ScannerSubscriptionSpec,
)
from src.strategy.scanner.strategy import ScannerStrategy as BaseScannerStrategy

__all__ = ["HighDemandLowSupplyScannerStrategy"]


def _coerce_schedule(
    value: ScannerScheduleConfig | Mapping[str, Any]
) -> ScannerScheduleConfig:
    if isinstance(value, ScannerScheduleConfig):
        return value
    if isinstance(value, Mapping):
        return ScannerScheduleConfig.from_mapping(value)
    raise TypeError("schedule must be a ScannerScheduleConfig or mapping")


def _coerce_subscription(
    value: ScannerSubscriptionSpec | Mapping[str, Any]
) -> ScannerSubscriptionSpec:
    if isinstance(value, ScannerSubscriptionSpec):
        return value
    if isinstance(value, Mapping):
        return ScannerSubscriptionSpec.from_mapping(value)
    raise TypeError("scanner_spec must be a ScannerSubscriptionSpec or mapping")


def _default_scanner_spec() -> ScannerSubscriptionSpec:
    return ScannerSubscriptionSpec(
        instrument="STK",
        location_code="STK.US.MAJOR",
        scan_code="TOP_PERC_GAIN",
        number_of_rows=50,
        filters={
            "volumeAbove": 500_000,
            "avgVolumeAbove": 300_000,
            "percentChangeAbove": 5,
            "priceAbove": 1,
            "priceBelow": 10,
            "floatSharesBelow": 10_000_000,
        },
    )


def _default_schedule() -> ScannerScheduleConfig:
    return ScannerScheduleConfig(
        frequency="daily",
        time_of_day=time(9, 35),
        timezone="America/New_York",
        weekdays=(0, 1, 2, 3, 4),
    )


def _default_child_parameters() -> dict[str, Any]:
    return {
        "symbol": "ES",
        "pressure_threshold": 150.0,
        "order_quantity": 1.0,
        "cooldown_seconds": 5,
    }


@dataclass(slots=True, kw_only=True)
class HighDemandLowSupplyScannerStrategy(BaseScannerStrategy):
    """Stocks scanner that forwards high-demand/low-float candidates to DOM momentum children."""

    strategy_type: ClassVar[str] = "scanner_high_demand_low_supply"
    name: str = "High Demand Low Supply Scanner"
    description: str = (
        "Filters stocks with significant gains and low float, forwarding them to DOM momentum children."
    )
    file_path: str = "src/strategies/scanner_strategy.py"
    summary_points: list[str] = field(default_factory=list)

    scanner_spec: ScannerSubscriptionSpec | Mapping[str, Any] = field(
        default_factory=_default_scanner_spec
    )
    schedule: ScannerScheduleConfig | Mapping[str, Any] = field(
        default_factory=_default_schedule
    )
    child_strategy_type: str = "dom_momentum"
    child_parameters: Mapping[str, Any] = field(
        default_factory=_default_child_parameters
    )
    max_children: int = 5
    selection_limit: int = 3
    run_on_start: bool = True

    def __post_init__(self) -> None:  # noqa: D401 - Base docstring inherited
        BaseScannerStrategy.__post_init__(self)

        spec = _coerce_subscription(self.scanner_spec)
        object.__setattr__(self, "scanner_spec", spec)

        schedule = _coerce_schedule(self.schedule)
        object.__setattr__(self, "schedule", schedule)

        child_strategy = str(self.child_strategy_type or "").strip() or "dom_momentum"
        object.__setattr__(self, "child_strategy_type", child_strategy)

        object.__setattr__(self, "child_parameters", dict(self.child_parameters))

        self.max_children = max(1, int(self.max_children))
        self.selection_limit = max(1, int(self.selection_limit))
        if self.selection_limit > self.max_children:
            self.selection_limit = self.max_children
        self.run_on_start = bool(self.run_on_start)

        self.summary_points = [
            "订阅美股主要市场股票扫描，限定价格在 1-10 美元区间",
            "要求当日/平均成交量放大且涨幅超过 5%，优先小流通股",
            "将候选列表交给 DOM Momentum 子策略批量执行",
        ]

        self.set_scanner_filter_definitions(
            {
                "volumeAbove": {
                    "type": "int",
                    "label": "Minimum Daily Volume",
                    "description": "要求当日成交量高于该阈值。",
                    "default": spec.filters.get("volumeAbove", 500_000),
                    "min": 0,
                    "max": 50_000_000,
                },
                "avgVolumeAbove": {
                    "type": "int",
                    "label": "Minimum Average Volume",
                    "description": "过去平均成交量必须高于该值。",
                    "default": spec.filters.get("avgVolumeAbove", 300_000),
                    "min": 0,
                    "max": 50_000_000,
                },
                "percentChangeAbove": {
                    "type": "float",
                    "label": "Percent Change Above",
                    "description": "筛选当日涨幅超过指定百分比的股票。",
                    "default": spec.filters.get("percentChangeAbove", 5.0),
                    "min": -100.0,
                    "max": 1000.0,
                },
                "priceAbove": {
                    "type": "float",
                    "label": "Price Above",
                    "description": "最低股价限制。",
                    "default": spec.filters.get("priceAbove", 1.0),
                    "min": 0.0,
                    "max": 5_000.0,
                },
                "priceBelow": {
                    "type": "float",
                    "label": "Price Below",
                    "description": "最高股价限制。",
                    "default": spec.filters.get("priceBelow", 10.0),
                    "min": 0.0,
                    "max": 10_000.0,
                },
                "floatSharesBelow": {
                    "type": "int",
                    "label": "Float Shares Below",
                    "description": "流通股数上限，以突出供应紧张的股票。",
                    "default": spec.filters.get("floatSharesBelow", 10_000_000),
                    "min": 0,
                    "max": 500_000_000,
                },
            }
        )

        parameter_definitions = {
            "max_children": {
                "type": "int",
                "default": self.max_children,
                "min": 1,
                "max": 20,
                "label": "Max Concurrent Children",
                "description": "允许同时运行的子策略实例数量上限。",
            },
            "selection_limit": {
                "type": "int",
                "default": self.selection_limit,
                "min": 1,
                "max": 20,
                "label": "Selection Limit",
                "description": "单次扫描选取的候选股票数量。",
            },
            "run_on_start": {
                "type": "bool",
                "default": self.run_on_start,
                "label": "Run Immediately",
                "description": "策略启动后是否立即执行一次扫描。",
            },
        }
        self.set_parameter_definitions(parameter_definitions)
