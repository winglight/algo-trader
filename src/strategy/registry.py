"""Strategy registry and configuration helpers."""

from __future__ import annotations

import logging

from dataclasses import dataclass
from datetime import datetime, time
from typing import TYPE_CHECKING, Any, Dict, Mapping, Type

from pydantic import BaseModel, Field

from .base import BaseStrategy, StrategyRegistrationError
from .schedule import DEFAULT_TIMEZONE, StrategyRuntimeConfig, StrategySchedule

if TYPE_CHECKING:  # pragma: no cover - import for typing only
    pass

__all__ = [
    "StrategyTemplateInfo",
    "StrategyConfigModel",
    "StrategyRegistry",
]

LOGGER = logging.getLogger(__name__)


class TimeWindowModel(BaseModel):
    start: time | str
    end: time | str

    def as_tuple(self) -> tuple[time | str, time | str]:
        return self.start, self.end


class StrategyScheduleModel(BaseModel):
    skip_weekends: bool = True
    windows: list[TimeWindowModel] = Field(default_factory=list)
    timezone: str | None = Field(
        DEFAULT_TIMEZONE,
        description="IANA timezone name for the schedule (None indicates fallback to default)",
    )
    timezone_notice: str | None = Field(
        None,
        description="Optional human-readable notice about inferred timezone handling",
    )


class StrategyConfigModel(BaseModel):
    id: int | None = Field(
        None,
        description="Database identifier for the persisted strategy configuration",
    )
    strategy_type: str
    title: str
    description: str | None = None
    enabled: bool = True
    parameters: dict[str, Any] = Field(default_factory=dict)
    schedule: StrategyScheduleModel | None = None
    scanner_profile: dict[str, Any] | None = Field(
        None,
        description="Configuration payload for scanner integrations",
    )
    scanner_schedule: dict[str, Any] | None = Field(
        None,
        description="Scheduling metadata for scanner strategies",
    )
    scanner_filter_definitions: dict[str, Any] | None = Field(
        None,
        description="Metadata describing configurable scanner filters",
    )
    scanner_tag_filters: dict[str, Any] | None = Field(
        None,
        description="Current scanner tag filter overrides applied to the profile",
    )
    child_strategy_type: str | None = Field(
        None,
        description="Template identifier used when spawning child strategies",
    )
    child_parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Default parameters applied to spawned child strategies",
    )
    max_children: int | None = Field(
        None,
        description="Maximum number of concurrently running child strategies",
    )
    selection_limit: int | None = Field(
        None,
        description="Maximum number of scanner selections to activate",
    )
    file_path: str | None = Field(
        None, description="Filesystem path of the backing strategy implementation",
    )
    strategy_origin: str = Field(
        "internal", description="Indicates whether the strategy is internal or external",
    )
    primary_symbol: str | None = Field(
        None, description="Primary trading symbol associated with the strategy",
    )
    data_source: str | None = Field(
        None, description="External market data source configured for the strategy",
    )
    trigger_count: int = Field(0, description="Number of times the strategy has been triggered")
    last_triggered_at: datetime | None = Field(
        None, description="Timestamp of the last time the strategy triggered",
    )


@dataclass(slots=True)
class StrategyTemplateInfo:
    identifier: str
    name: str
    description: str
    parameters: Mapping[str, Mapping[str, Any]]


class StrategyRegistry:
    """Register strategy templates and instantiate strategies from config payloads."""

    def __init__(self) -> None:
        self._templates: Dict[str, Type[BaseStrategy]] = {}

    def register(
        self, strategy_cls: Type[BaseStrategy], *, identifier: str | None = None
    ) -> None:
        identifier = identifier or getattr(strategy_cls, "strategy_type", None)
        if not identifier:
            identifier = strategy_cls.__name__
        if identifier in self._templates:
            raise StrategyRegistrationError(f"Strategy template '{identifier}' already registered")
        self._templates[identifier] = strategy_cls

    def reset(self, templates: Mapping[str, Type[BaseStrategy]] | None = None) -> None:
        self._templates.clear()
        if not templates:
            return
        for identifier, strategy_cls in templates.items():
            self.register(strategy_cls, identifier=identifier)

    def unregister(self, identifier: str) -> None:
        self._templates.pop(identifier, None)

    def get_template(self, identifier: str) -> Type[BaseStrategy] | None:
        """Return the registered strategy template for *identifier* if available."""

        return self._templates.get(identifier)

    def list_templates(self) -> list[StrategyTemplateInfo]:
        templates: list[StrategyTemplateInfo] = []
        for identifier, strategy_cls in self._templates.items():
            instance = strategy_cls(name=identifier)
            templates.append(
                StrategyTemplateInfo(
                    identifier=identifier,
                    name=getattr(strategy_cls, "__name__", identifier),
                    description=getattr(instance, "description", identifier),
                    parameters=instance.get_parameter_definitions(),
                )
            )
        return templates

    def create_instance(self, config: StrategyConfigModel) -> BaseStrategy:
        try:
            strategy_cls = self._templates[config.strategy_type]
        except KeyError as exc:
            raise StrategyRegistrationError(
                f"Unknown strategy template '{config.strategy_type}'"
            ) from exc

        # Resolve primary symbol for runtime configuration
        primary_symbol: str | None = None
        if isinstance(config.primary_symbol, str) and config.primary_symbol.strip():
            primary_symbol = config.primary_symbol.strip()
        else:
            params = dict(config.parameters or {})
            for key in ("primary_symbol", "symbol", "ticker"):
                value = params.get(key)
                if isinstance(value, str) and value.strip():
                    primary_symbol = value.strip()
                    break

        runtime_config = StrategyRuntimeConfig(
            name=config.title,
            schedule=self._build_schedule(config.schedule),
            primary_symbol=primary_symbol,
        )
        strategy = strategy_cls(
            name=config.title,
            description=config.description or config.title,
            runtime_config=runtime_config,
            enabled=config.enabled,
        )
        if config.id is not None:
            try:
                strategy.identifier = int(config.id)
            except (TypeError, ValueError):
                strategy.identifier = config.id

        if config.file_path:
            setattr(strategy, "file_path", config.file_path)
        if config.scanner_filter_definitions:
            strategy.set_scanner_filter_definitions(config.scanner_filter_definitions)
        if config.scanner_tag_filters and hasattr(strategy, "scanner_tag_filters"):
            try:
                setattr(strategy, "scanner_tag_filters", dict(config.scanner_tag_filters))
            except Exception:
                LOGGER.debug(
                    "Failed to assign scanner_tag_filters on %s", config.strategy_type, exc_info=True
                )
        if config.parameters:
            parameters = dict(config.parameters)
            definitions = strategy.get_parameter_definitions()
            reserved_parameter_keys = {"exit_config"}
            exit_payload = None
            raw_exit_config = parameters.get("exit_config")
            if isinstance(raw_exit_config, dict):
                exit_payload = raw_exit_config
            if definitions:
                # If the strategy defines a configurable 'symbol' but the config didn't
                # provide one, default it from primary_symbol for smoother bootstrap
                if "symbol" in definitions and "symbol" not in parameters:
                    primary_symbol = (
                        config.primary_symbol.strip() if isinstance(config.primary_symbol, str) else None
                    )
                    if not primary_symbol:
                        alt_params = dict(config.parameters or {})
                        for key in ("primary_symbol", "ticker"):
                            value = alt_params.get(key)
                            if isinstance(value, str) and value.strip():
                                primary_symbol = value.strip()
                                break
                    if primary_symbol:
                        parameters["symbol"] = primary_symbol
                if "symbol" not in definitions:
                    parameters.pop("symbol", None)
                # Global blocklist for noisy/unused keys across all strategies
                for key in (
                    "max_pressure_threshold",
                    "min_pressure_threshold",
                    "subscription_id",
                    "subscrition_id",
                ):
                    parameters.pop(key, None)

                allowed_keys = set(definitions) | reserved_parameter_keys
                unknown_keys = [
                    key for key in list(parameters) if key not in allowed_keys
                ]
                if unknown_keys:
                    # Reduce log noise: only log at INFO level to avoid warning spam
                    LOGGER.info(
                        "Dropping unsupported parameters for %s: %s",
                        config.strategy_type,
                        ", ".join(sorted(unknown_keys)),
                    )
                    for key in unknown_keys:
                        parameters.pop(key, None)
            original_params = dict(parameters)
            if exit_payload is None:
                value = original_params.get("exit_config")
                if isinstance(value, dict):
                    exit_payload = value
            apply_params = dict(original_params)
            apply_params.pop("exit_config", None)
            if definitions:
                unknown_keys = [key for key in list(apply_params) if key not in definitions]
                for key in unknown_keys:
                    apply_params.pop(key, None)
            persisted_params = dict(apply_params)
            if exit_payload is not None:
                persisted_params["exit_config"] = exit_payload
            config.parameters = persisted_params
            if apply_params:
                strategy.apply_parameter_updates(apply_params)

        try:
            exit_payload = None
            if isinstance(config.parameters, dict):
                value = config.parameters.get("exit_config")
                if isinstance(value, dict):
                    exit_payload = value
            if exit_payload is not None:
                strategy.configure_exit(exit_payload)
        except Exception:
            pass

        if config.scanner_profile:
            from .scanner.models import ScannerSubscriptionSpec

            apply_profile = getattr(strategy, "apply_scanner_profile", None)
            if callable(apply_profile):
                try:
                    profile_payload = dict(config.scanner_profile)
                    if config.scanner_tag_filters:
                        profile_payload.setdefault("filters", dict(config.scanner_tag_filters))
                    apply_profile(profile_payload)
                except Exception:  # pragma: no cover - defensive bridge
                    LOGGER.warning(
                        "Failed to apply scanner profile to %s", config.strategy_type, exc_info=True
                    )
            elif hasattr(strategy, "scanner_spec"):
                try:
                    spec = ScannerSubscriptionSpec.from_mapping(config.scanner_profile)
                except (TypeError, ValueError):
                    LOGGER.warning(
                        "Invalid scanner profile for %s; skipping", config.strategy_type,
                    )
                else:
                    setattr(strategy, "scanner_spec", spec)

        if config.scanner_schedule:
            from .scanner.models import ScannerScheduleConfig

            try:
                schedule_model = ScannerScheduleConfig.from_mapping(config.scanner_schedule)
            except (TypeError, ValueError):
                LOGGER.warning(
                    "Invalid scanner schedule for %s; skipping", config.strategy_type,
                )
            else:
                apply_schedule = getattr(strategy, "apply_scanner_schedule", None)
                if callable(apply_schedule):
                    try:
                        apply_schedule(schedule_model)
                    except Exception:  # pragma: no cover - defensive bridge
                        LOGGER.warning(
                            "Failed to apply scanner schedule to %s",
                            config.strategy_type,
                            exc_info=True,
                        )
                else:
                    setattr(strategy, "schedule", schedule_model)
                    try:
                        describe = schedule_model.describe()
                    except Exception:  # pragma: no cover - defensive bridge
                        describe = None
                    if describe is not None:
                        setattr(strategy, "scanner_schedule", describe)

        return strategy

    @staticmethod
    def _build_schedule(model: StrategyScheduleModel | None) -> StrategySchedule:
        if model is None:
            return StrategySchedule()

        windows = [window.as_tuple() for window in model.windows]

        return StrategySchedule(
            windows=windows,
            skip_weekends=model.skip_weekends,
            timezone=model.timezone,
        )
