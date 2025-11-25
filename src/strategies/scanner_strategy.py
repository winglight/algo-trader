"""Scanner strategy templates."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from typing import Any, ClassVar, Mapping, Sequence

from src.strategy.scanner.models import (
    ScannerScheduleConfig,
    ScannerSubscriptionSpec,
)
from src.strategy.scanner.strategy import ScannerStrategy as BaseScannerStrategy
from .templates import StrategyTemplate

__all__ = ["GenericScannerStrategy", "HighDemandLowSupplyScannerStrategy"]


def _coerce_schedule(
    value: ScannerScheduleConfig | Mapping[str, Any] | None,
) -> ScannerScheduleConfig:
    if value is None:
        raise TypeError("schedule must be provided")
    if isinstance(value, ScannerScheduleConfig):
        return value
    if isinstance(value, Mapping):
        return ScannerScheduleConfig.from_mapping(value)
    raise TypeError("schedule must be a ScannerScheduleConfig or mapping")


def _coerce_subscription(
    value: ScannerSubscriptionSpec | Mapping[str, Any] | None,
) -> ScannerSubscriptionSpec:
    if value is None:
        raise TypeError("scanner_spec must be provided")
    if isinstance(value, ScannerSubscriptionSpec):
        return value
    if isinstance(value, Mapping):
        return ScannerSubscriptionSpec.from_mapping(value)
    raise TypeError("scanner_spec must be a ScannerSubscriptionSpec or mapping")


@dataclass(slots=True, kw_only=True)
class GenericScannerStrategy(BaseScannerStrategy, StrategyTemplate):
    """Configurable base template for Interactive Brokers scanner strategies."""

    strategy_type: ClassVar[str] = "scanner_generic"
    name: str = "Generic Scanner Strategy"
    description: str = "Interactive Brokers market scanner parent strategy"
    file_path: str = "src/strategies/scanner_strategy.py"
    summary_points: list[str] = field(default_factory=list)

    instrument: str | None = None
    location_code: str | None = None
    scan_code: str | None = None
    number_of_rows: int | None = None
    scanner_filters: Mapping[str, Any] | None = None
    scanner_options: Mapping[str, Any] | None = None
    scanner_spec: ScannerSubscriptionSpec | Mapping[str, Any] | None = None
    scanner_tag_filters: Mapping[str, Any] | None = None

    schedule: ScannerScheduleConfig | Mapping[str, Any] | None = None
    child_strategy_type: str | None = None
    child_parameters: Mapping[str, Any] | None = None
    max_children: int | None = None
    selection_limit: int | None = None
    run_on_start: bool = True

    def __post_init__(self) -> None:  # noqa: D401 - Base docstring inherited
        BaseScannerStrategy.__post_init__(self)

        spec_value = getattr(self, "scanner_spec", None)
        spec = self._apply_scanner_spec(spec_value)
        schedule_value = getattr(self, "schedule", None)
        schedule = self._apply_scanner_schedule(schedule_value)

        child_strategy = str(self.child_strategy_type or "").strip() or self.default_child_strategy_type()
        object.__setattr__(self, "child_strategy_type", child_strategy)

        child_parameters = self._merge_child_parameters(self.child_parameters)
        object.__setattr__(self, "child_parameters", child_parameters)

        self.max_children = self._coerce_positive_int(
            self.max_children, self.default_max_children(), minimum=1
        )
        self.selection_limit = self._coerce_positive_int(
            self.selection_limit, self.default_selection_limit(), minimum=1
        )
        if self.selection_limit > self.max_children:
            self.selection_limit = self.max_children
        self.run_on_start = bool(self.run_on_start)

        summary = list(self.default_summary_points())
        if summary and not self.summary_points:
            self.summary_points = summary

        self._refresh_filter_metadata(spec)
        self._refresh_parameter_metadata()

        object.__setattr__(self, "scanner_schedule", schedule.describe())
        object.__setattr__(self, "scanner_tag_filters", dict(spec.filters))
        object.__setattr__(self, "scanner_profile", self.scanner_profile_payload())

    # ------------------------------------------------------------------
    @classmethod
    def coerce_scanner_spec(
        cls, value: ScannerSubscriptionSpec | Mapping[str, Any]
    ) -> ScannerSubscriptionSpec:
        """Coerce *value* into a :class:`ScannerSubscriptionSpec`."""

        return _coerce_subscription(value)

    # ------------------------------------------------------------------
    @classmethod
    def coerce_schedule(
        cls, value: ScannerScheduleConfig | Mapping[str, Any]
    ) -> ScannerScheduleConfig:
        """Coerce *value* into a :class:`ScannerScheduleConfig`."""

        return _coerce_schedule(value)

    # ------------------------------------------------------------------
    def apply_scanner_profile(
        self, profile: ScannerSubscriptionSpec | Mapping[str, Any] | None
    ) -> ScannerSubscriptionSpec | None:
        """Apply a scanner profile payload to the strategy."""

        if profile is None:
            return None
        spec = self._apply_scanner_spec(profile)
        self._refresh_filter_metadata(spec)
        object.__setattr__(self, "scanner_tag_filters", dict(spec.filters))
        object.__setattr__(self, "scanner_profile", self.scanner_profile_payload())
        return spec

    # ------------------------------------------------------------------
    def apply_scanner_schedule(
        self, schedule: ScannerScheduleConfig | Mapping[str, Any] | None
    ) -> ScannerScheduleConfig | None:
        """Apply a scanner execution schedule to the strategy."""

        if schedule is None:
            schedule = self.default_schedule()
        schedule_model = self.coerce_schedule(schedule)
        object.__setattr__(self, "schedule", schedule_model)
        object.__setattr__(self, "scanner_schedule", schedule_model.describe())
        return schedule_model

    # ------------------------------------------------------------------
    def scanner_profile_payload(self) -> dict[str, Any]:
        """Return a serialisable payload describing the scanner profile."""

        spec = getattr(self, "scanner_spec", None)
        if isinstance(spec, ScannerSubscriptionSpec):
            payload = spec.to_ib_payload()
            payload["filters"] = dict(spec.filters)
            if spec.options:
                payload["options"] = dict(spec.options)
            return payload
        if isinstance(spec, Mapping):
            return dict(spec)
        to_payload = getattr(spec, "to_ib_payload", None)
        if callable(to_payload):
            payload = to_payload()
            if isinstance(payload, Mapping):
                return dict(payload)
        return {}

    # ------------------------------------------------------------------
    def default_scanner_filters(self) -> Mapping[str, Any]:
        return {
            "volumeAbove": 500_000,
            "avgVolumeAbove": 300_000,
            "priceAbove": 1.0,
            "priceBelow": 10.0,
        }

    # ------------------------------------------------------------------
    def default_scanner_options(self) -> Mapping[str, Any]:
        return {}

    # ------------------------------------------------------------------
    def default_schedule(self) -> ScannerScheduleConfig:
        return ScannerScheduleConfig(
            frequency="daily",
            time_of_day=time(9, 35),
            timezone="America/New_York",
            weekdays=(0, 1, 2, 3, 4),
        )

    # ------------------------------------------------------------------
    def default_child_parameters(self) -> Mapping[str, Any]:
        return {
            "symbol": "ES",
            "pressure_threshold": 150.0,
            "order_quantity": 1.0,
            "cooldown_seconds": 5,
        }

    # ------------------------------------------------------------------
    def default_child_strategy_type(self) -> str:
        return "dom_momentum"

    # ------------------------------------------------------------------
    def default_max_children(self) -> int:
        return 5

    # ------------------------------------------------------------------
    def default_selection_limit(self) -> int:
        return 3

    # ------------------------------------------------------------------
    def default_summary_points(self) -> Sequence[str]:
        return []

    # ------------------------------------------------------------------
    def default_scanner_filter_definitions(
        self, spec: ScannerSubscriptionSpec
    ) -> Mapping[str, Mapping[str, Any]]:
        filters = dict(spec.filters)
        return {
            "volumeAbove": {
                "type": "int",
                "label": "Minimum Daily Volume",
                "description": "要求当日成交量高于该阈值。",
                "default": filters.get("volumeAbove", 500_000),
                "min": 0,
                "max": 50_000_000,
            },
            "avgVolumeAbove": {
                "type": "int",
                "label": "Minimum Average Volume",
                "description": "过去平均成交量必须高于该值。",
                "default": filters.get("avgVolumeAbove", 300_000),
                "min": 0,
                "max": 50_000_000,
            },
            "priceAbove": {
                "type": "float",
                "label": "Price Above",
                "description": "最低股价限制。",
                "default": filters.get("priceAbove", 1.0),
                "min": 0.0,
                "max": 5_000.0,
            },
            "priceBelow": {
                "type": "float",
                "label": "Price Below",
                "description": "最高股价限制。",
                "default": filters.get("priceBelow", 10.0),
                "min": 0.0,
                "max": 10_000.0,
            },
        }

    # ------------------------------------------------------------------
    def default_parameter_definitions(self) -> Mapping[str, Mapping[str, Any]]:
        return {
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

    # ------------------------------------------------------------------
    def _apply_scanner_spec(
        self, value: ScannerSubscriptionSpec | Mapping[str, Any] | None
    ) -> ScannerSubscriptionSpec:
        if value is None:
            filters = self._merge_mappings(
                self.default_scanner_filters(), self.scanner_filters
            )
            options = self._merge_mappings(
                self.default_scanner_options(), self.scanner_options
            )
            spec = ScannerSubscriptionSpec(
                instrument=str(self.instrument or self.default_instrument()),
                location_code=str(self.location_code or self.default_location_code()),
                scan_code=str(self.scan_code or self.default_scan_code()),
                number_of_rows=int(self.number_of_rows or self.default_number_of_rows()),
                filters=filters,
                options=options,
            )
        else:
            spec = self.coerce_scanner_spec(value)
            filters = self._merge_mappings(spec.filters, self.scanner_filters)
            options = self._merge_mappings(spec.options, self.scanner_options)
            spec = ScannerSubscriptionSpec(
                instrument=spec.instrument,
                location_code=spec.location_code,
                scan_code=spec.scan_code,
                number_of_rows=spec.number_of_rows,
                filters=filters,
                options=options,
            )

        spec = self._sanitize_spec(spec)
        object.__setattr__(self, "scanner_spec", spec)
        object.__setattr__(self, "instrument", spec.instrument)
        object.__setattr__(self, "location_code", spec.location_code)
        object.__setattr__(self, "scan_code", spec.scan_code)
        object.__setattr__(self, "number_of_rows", spec.number_of_rows)
        return spec

    # ------------------------------------------------------------------
    def _apply_scanner_schedule(
        self, value: ScannerScheduleConfig | Mapping[str, Any] | None
    ) -> ScannerScheduleConfig:
        if value is None:
            schedule = self.default_schedule()
        else:
            schedule = self.coerce_schedule(value)
        object.__setattr__(self, "schedule", schedule)
        return schedule

    # ------------------------------------------------------------------
    def _merge_child_parameters(
        self, overrides: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        base = dict(self.default_child_parameters())
        if isinstance(overrides, Mapping):
            base.update(dict(overrides))
        return base

    # ------------------------------------------------------------------
    def _coerce_positive_int(
        self, value: int | None, default: int, *, minimum: int
    ) -> int:
        try:
            if value is None:
                raise ValueError
            coerced = int(value)
        except (TypeError, ValueError):
            coerced = default
        if coerced < minimum:
            coerced = minimum
        return coerced

    # ------------------------------------------------------------------
    def _merge_mappings(
        self,
        base: Mapping[str, Any] | None,
        overrides: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        if isinstance(base, Mapping):
            merged.update(base)
        if isinstance(overrides, Mapping):
            merged.update(dict(overrides))
        return merged

    # ------------------------------------------------------------------
    def _sanitize_spec(self, spec: ScannerSubscriptionSpec) -> ScannerSubscriptionSpec:
        filters = {
            key: value for key, value in spec.filters.items() if key != "floatSharesBelow"
        }
        if filters is spec.filters:
            return spec
        return ScannerSubscriptionSpec(
            instrument=spec.instrument,
            location_code=spec.location_code,
            scan_code=spec.scan_code,
            number_of_rows=spec.number_of_rows,
            filters=filters,
            options=dict(spec.options),
        )

    # ------------------------------------------------------------------
    def _refresh_filter_metadata(self, spec: ScannerSubscriptionSpec) -> None:
        definitions = self.default_scanner_filter_definitions(spec)
        self.set_scanner_filter_definitions(definitions)

    # ------------------------------------------------------------------
    def _refresh_parameter_metadata(self) -> None:
        self.set_parameter_definitions(self.default_parameter_definitions())

    # ------------------------------------------------------------------
    def default_instrument(self) -> str:
        return "STK"

    # ------------------------------------------------------------------
    def default_location_code(self) -> str:
        return "STK.US.MAJOR"

    # ------------------------------------------------------------------
    def default_scan_code(self) -> str:
        return "TOP_PERC_GAIN"

    # ------------------------------------------------------------------
    def default_number_of_rows(self) -> int:
        return 50


@dataclass(slots=True, kw_only=True)
class HighDemandLowSupplyScannerStrategy(GenericScannerStrategy):
    """Stocks scanner that forwards high-demand candidates to DOM momentum children."""

    strategy_type: ClassVar[str] = "scanner_high_demand_low_supply"
    name: str = "High Demand Low Supply Scanner"
    description: str = (
        "Filters stocks with significant gains and healthy liquidity, forwarding them to DOM momentum children."
    )

    def default_summary_points(self) -> Sequence[str]:
        return [
            "订阅美股主要市场股票扫描，限定价格在 1-10 美元区间",
            "要求当日/平均成交量放大，优先锁定动能显著的标的",
            "将候选列表交给 DOM Momentum 子策略批量执行",
        ]
