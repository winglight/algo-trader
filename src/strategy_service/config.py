"""Configuration helpers for the Strategy service application."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Tuple

from src.common.env_shared import parse_env_file
from src.common.service_channels import resolve_account_channels

__all__ = [
    "ScreenerDefaults",
    "PredictiveFusionDefaults",
    "PredictiveSettings",
    "StrategyServiceSettings",
    "load_strategy_service_settings",
    "load_strategy_example_defaults",
]


@dataclass(slots=True, frozen=True)
class ScreenerDefaults:
    """Default configuration applied to screener strategies."""

    scan_code: str = "TOP_PERC_GAIN"
    location_code: str = "STK.US.MAJOR"
    instrument: str = "STK"
    selection_limit: int = 3


@dataclass(slots=True, frozen=True)
class PredictiveFusionDefaults:
    """Default fusion configuration applied by predictive strategies."""

    strategy: str = "late"
    news_weight: float = 0.5
    confidence_threshold: float = 0.6
    enable_news_features: bool = False
    news_model_version: str | None = None


@dataclass(slots=True, frozen=True)
class PredictiveSettings:
    """Runtime configuration for predictive strategies."""

    result_channel: str = "ai_model_ops.result"
    activation_channel: str = "ai_model_ops.model.activated"
    model_name: str = "trend_probability"
    fusion_defaults: PredictiveFusionDefaults = field(
        default_factory=PredictiveFusionDefaults
    )


@dataclass(slots=True, frozen=True)
class StrategyServiceSettings:
    """Runtime configuration for the Strategy FastAPI service."""

    app_name: str = "Strategy Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = False
    cors_allow_origins: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_methods: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_headers: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    request_id_header: str = "X-Request-ID"
    status_channel: str = "strategy.status"
    metrics_channel: str = "strategy.metric"
    intent_channel: str = "strategy.intent"
    audit_channel: str = "strategy.audit"
    intent_trader_roles: Tuple[str, ...] = ("trader", "trader_admin", "admin")
    intent_admin_roles: Tuple[str, ...] = ("trader_admin", "admin")
    publish_status_events: bool = True
    publish_metric_events: bool = True
    metrics_refresh_interval: float = 0.0
    performance_periods: Tuple[str, ...] = ("day", "week", "month", "all")
    market_timezone: str = "UTC"
    strategy_source_dir: str = "src/strategies"
    strategy_package: str = "src.strategies"
    screener_results_channel: str = "strategy.screener"
    screener_metadata_cache_path: str | None = str(
        (Path.home() / ".cache" / "algo-trader" / "screener_metadata.json")
    )
    market_data_channel_prefix: str | None = None
    market_data_dom_channel: str | None = None
    market_data_ticker_channel: str | None = None
    market_data_bar_channel: str | None = None
    market_data_rest_base_url: str | None = "http://127.0.0.1:8102"
    market_data_rest_timeout: float = 20.0
    market_data_rest_instruments: Tuple[Tuple[str, str | None], ...] = tuple()
    market_data_dom_throttle_seconds: float | None = 0.05
    market_data_ticker_throttle_seconds: float | None = 0.05
    market_data_bar_throttle_seconds: float | None = 1.0
    market_data_dom_refresh_seconds: float | None = 5.0
    market_data_retry_interval_seconds: float | None = 5.0
    strategy_schedule_sync_interval_seconds: float | None = 30.0
    market_data_stream_supervisor_interval_seconds: float | None = 30.0
    market_data_inactivity_threshold_seconds: float | None = 180.0
    market_data_recovery_max_attempts: int = 3
    pubsub_heartbeat_interval_seconds: float | None = 15.0
    pubsub_idle_timeout_seconds: float | None = 0.0
    orders_service_base_url: str | None = None
    orders_service_timeout: float = 30.0
    orders_channel_prefix: str | None = None
    orders_status_channel: str | None = "orders.status"
    orders_fill_channel: str | None = "orders.fill"
    news_trade_signal_channel: str | None = "news_service.trade_signals"
    account_service_base_url: str | None = None
    account_service_timeout: float = 30.0
    account_channel_prefix: str | None = None
    account_positions_channel: str | None = "account.positions"
    exit_cooldown_seconds: float = 60.0
    reverse_signal_min_hold_seconds: float = 180.0
    exit_position_epsilon: float = 1e-4
    dom_guardrails_enabled: bool = True
    dom_guardrails_entry_enabled: bool = True
    dom_guardrails_entry_timezone: str = "America/New_York"
    dom_guardrails_entry_allowed_windows: Tuple[str, ...] = ("07:00-16:00",)
    dom_guardrails_entry_min_vol_ticks: float = 0.8
    dom_guardrails_entry_max_spread_ticks: float = 2.0
    dom_guardrails_entry_min_total_depth: float = 0.0
    dom_guardrails_manual_enabled: bool = True
    dom_guardrails_manual_cooldown_seconds: float = 300.0
    dom_guardrails_post_exit_cooldown_seconds: float = 30.0
    dom_guardrails_data_quality_enabled: bool = True
    dom_guardrails_block_on_data_quality_red: bool = True
    dom_guardrails_adaptive_sltp_enabled: bool = True
    dom_guardrails_adaptive_sltp_k_sl: float = 2.0
    dom_guardrails_adaptive_sltp_min_sl_ticks: float = 4.0
    dom_guardrails_adaptive_sltp_max_sl_ticks: float = 40.0
    dom_guardrails_adaptive_rr: float = 2.0
    dom_guardrails_progress_enabled: bool = True
    dom_guardrails_progress_min_hold_seconds: float = 120.0
    dom_guardrails_progress_grace_seconds: float = 30.0
    dom_guardrails_progress_min_ticks: float = 2.0
    dom_guardrails_progress_max_hold_seconds: float = 300.0
    dom_guardrails_partial_tp_enabled: bool = True
    dom_guardrails_partial_tp_levels_r: Tuple[float, ...] = (1.0, 2.0)
    dom_guardrails_partial_tp_fractions: Tuple[float, ...] = (0.5, 0.5)
    dom_guardrails_intent_enabled: bool = True
    service_registry_enabled: bool = True
    service_registry_name: str = "strategy"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8104
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    orders_service_name: str = "orders"
    risk_service_name: str = "risk"
    market_data_service_name: str = "market-data"
    account_service_name: str = "account"
    screener_defaults: ScreenerDefaults = field(default_factory=ScreenerDefaults)
    predictive: PredictiveSettings = field(default_factory=PredictiveSettings)
    threshold_model_endpoint: str | None = None
    threshold_model_timeout_seconds: float = 0.25
    threshold_model_auth_token: str | None = None


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _split_env_float_list(value: str | None) -> tuple[float, ...]:
    if not value:
        return tuple()
    parsed: list[float] = []
    for item in value.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            parsed.append(float(token))
        except (TypeError, ValueError):
            continue
    return tuple(parsed)


def _build_predictive_settings(
    env_map: Mapping[str, str],
    defaults: PredictiveSettings,
) -> PredictiveSettings:
    result_channel = env_map.get(
        "STRATEGY_PREDICTIVE_RESULT_CHANNEL", defaults.result_channel
    )
    activation_channel = env_map.get(
        "STRATEGY_PREDICTIVE_ACTIVATION_CHANNEL", defaults.activation_channel
    )
    model_name = env_map.get("STRATEGY_PREDICTIVE_MODEL_NAME", defaults.model_name)

    fusion_defaults = defaults.fusion_defaults
    strategy = env_map.get(
        "STRATEGY_PREDICTIVE_FUSION_STRATEGY", fusion_defaults.strategy
    )
    news_weight_value = _coerce_float(
        env_map.get("STRATEGY_PREDICTIVE_FUSION_NEWS_WEIGHT"),
        default=fusion_defaults.news_weight,
    )
    confidence_value = _coerce_float(
        env_map.get("STRATEGY_PREDICTIVE_FUSION_CONFIDENCE_THRESHOLD"),
        default=fusion_defaults.confidence_threshold,
    )
    enabled = _coerce_bool(
        env_map.get("STRATEGY_PREDICTIVE_FUSION_ENABLE_NEWS_FEATURES"),
        default=fusion_defaults.enable_news_features,
    )
    news_model_version = _coerce_optional_str(
        env_map.get("STRATEGY_PREDICTIVE_FUSION_NEWS_MODEL_VERSION")
    )
    fusion_defaults = PredictiveFusionDefaults(
        strategy=str(strategy) if strategy is not None else fusion_defaults.strategy,
        news_weight=news_weight_value,
        confidence_threshold=confidence_value,
        enable_news_features=enabled,
        news_model_version=news_model_version or fusion_defaults.news_model_version,
    )

    return PredictiveSettings(
        result_channel=result_channel,
        activation_channel=activation_channel,
        model_name=model_name,
        fusion_defaults=fusion_defaults,
    )


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text == "":
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text == "":
        return default
    try:
        return int(text)
    except (TypeError, ValueError):
        return default


def _coerce_optional_float(value: str | None, *, default: float | None) -> float | None:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text == "":
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def _coerce_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip()


def _select_env_value(env: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        if key in env:
            return env[key]
    return None


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    return str(value)


def load_strategy_example_defaults() -> dict[str, str]:
    """Return default environment values for the Strategy service."""

    root_dir = Path(__file__).resolve().parents[2]
    example_path = root_dir / "config" / "strategy_service.env.example"
    if example_path.exists():
        return parse_env_file(example_path)

    defaults = StrategyServiceSettings()
    baseline: dict[str, object] = {
        "STRATEGY_APP_NAME": defaults.app_name,
        "STRATEGY_APP_VERSION": defaults.version,
        "STRATEGY_APP_DEBUG": defaults.debug,
        "STRATEGY_DOCS_URL": defaults.docs_url,
        "STRATEGY_REDOC_URL": defaults.redoc_url,
        "STRATEGY_OPENAPI_URL": defaults.openapi_url,
        "STRATEGY_CORS_ENABLED": defaults.cors_enabled,
        "STRATEGY_CORS_ALLOW_ORIGINS": defaults.cors_allow_origins,
        "STRATEGY_CORS_ALLOW_METHODS": defaults.cors_allow_methods,
        "STRATEGY_CORS_ALLOW_HEADERS": defaults.cors_allow_headers,
        "STRATEGY_REQUEST_ID_HEADER": defaults.request_id_header,
        "STRATEGY_STATUS_CHANNEL": defaults.status_channel,
        "STRATEGY_METRICS_CHANNEL": defaults.metrics_channel,
        "STRATEGY_INTENT_CHANNEL": defaults.intent_channel,
        "STRATEGY_AUDIT_CHANNEL": defaults.audit_channel,
        "STRATEGY_INTENT_TRADER_ROLES": ",".join(defaults.intent_trader_roles),
        "STRATEGY_INTENT_ADMIN_ROLES": ",".join(defaults.intent_admin_roles),
        "STRATEGY_NEWS_TRADE_SIGNAL_CHANNEL": defaults.news_trade_signal_channel or "",
        "STRATEGY_PUBLISH_STATUS_EVENTS": defaults.publish_status_events,
        "STRATEGY_PUBLISH_METRIC_EVENTS": defaults.publish_metric_events,
        "STRATEGY_METRICS_REFRESH_INTERVAL": defaults.metrics_refresh_interval,
        "STRATEGY_PERFORMANCE_PERIODS": defaults.performance_periods,
        "STRATEGY_MARKET_TIMEZONE": defaults.market_timezone,
        "STRATEGY_SOURCE_DIR": defaults.strategy_source_dir,
        "STRATEGY_PACKAGE": defaults.strategy_package,
        "STRATEGY_MARKET_DATA_BASE_URL": (
            defaults.market_data_rest_base_url or ""
        ),
        "STRATEGY_MARKET_DATA_DOM_THROTTLE_SECONDS": (
            defaults.market_data_dom_throttle_seconds
        ),
        "STRATEGY_MARKET_DATA_TICKER_THROTTLE_SECONDS": (
            defaults.market_data_ticker_throttle_seconds
        ),
        "STRATEGY_MARKET_DATA_BAR_THROTTLE_SECONDS": (
            defaults.market_data_bar_throttle_seconds
        ),
        "STRATEGY_MARKET_DATA_RETRY_INTERVAL": (
            defaults.market_data_retry_interval_seconds
        ),
        "STRATEGY_SCHEDULE_SYNC_INTERVAL_SECONDS": (
            defaults.strategy_schedule_sync_interval_seconds
        ),
        "STRATEGY_MARKET_DATA_STREAM_SUPERVISOR_INTERVAL": (
            defaults.market_data_stream_supervisor_interval_seconds
        ),
        "STRATEGY_MARKET_DATA_INACTIVITY_THRESHOLD_SECONDS": (
            defaults.market_data_inactivity_threshold_seconds
        ),
        "STRATEGY_MARKET_DATA_RECOVERY_MAX_ATTEMPTS": (
            defaults.market_data_recovery_max_attempts
        ),
        "STRATEGY_PUBSUB_HEARTBEAT_INTERVAL_SECONDS": (
            defaults.pubsub_heartbeat_interval_seconds
        ),
        "STRATEGY_PUBSUB_IDLE_TIMEOUT_SECONDS": (
            defaults.pubsub_idle_timeout_seconds
        ),
        "STRATEGY_ACCOUNT_BASE_URL": (
            defaults.account_service_base_url or "http://127.0.0.1:8100"
        ),
        "STRATEGY_ACCOUNT_TIMEOUT": defaults.account_service_timeout,
        "STRATEGY_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "STRATEGY_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "STRATEGY_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "STRATEGY_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "STRATEGY_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "STRATEGY_SERVICE_REGISTRY_URL": defaults.service_registry_url,
        "STRATEGY_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "STRATEGY_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "STRATEGY_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": (
            defaults.service_registry_registration_attempts
        ),
        "STRATEGY_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode,
        "STRATEGY_SERVICE_REGISTRY_DOCKER_CONTAINER": (
            defaults.service_registry_docker_container
        ),
        "STRATEGY_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host,
        "STRATEGY_SERVICE_DISCOVERY_ENABLED": defaults.service_discovery_enabled,
        "STRATEGY_SERVICE_DISCOVERY_REGISTRY_KEY": (
            defaults.service_discovery_registry_key
        ),
        "STRATEGY_ORDERS_STATUS_CHANNEL": defaults.orders_status_channel,
        "STRATEGY_ORDERS_FILL_CHANNEL": defaults.orders_fill_channel,
        "STRATEGY_ACCOUNT_POSITIONS_CHANNEL": defaults.account_positions_channel,
        "STRATEGY_EXIT_COOLDOWN_SECONDS": defaults.exit_cooldown_seconds,
        "STRATEGY_REVERSE_SIGNAL_MIN_HOLD_SECONDS": defaults.reverse_signal_min_hold_seconds,
        "STRATEGY_EXIT_POSITION_EPSILON": defaults.exit_position_epsilon,
        "STRATEGY_DOM_GUARDRAILS_ENABLED": defaults.dom_guardrails_enabled,
        "STRATEGY_DOM_GUARDRAILS_ENTRY_ENABLED": defaults.dom_guardrails_entry_enabled,
        "STRATEGY_DOM_GUARDRAILS_ENTRY_TIMEZONE": defaults.dom_guardrails_entry_timezone,
        "STRATEGY_DOM_GUARDRAILS_ENTRY_WINDOWS": ",".join(
            defaults.dom_guardrails_entry_allowed_windows
        ),
        "STRATEGY_DOM_GUARDRAILS_MIN_ENTRY_VOL_TICKS": (
            defaults.dom_guardrails_entry_min_vol_ticks
        ),
        "STRATEGY_DOM_GUARDRAILS_MAX_SPREAD_TICKS": (
            defaults.dom_guardrails_entry_max_spread_ticks
        ),
        "STRATEGY_DOM_GUARDRAILS_MIN_TOTAL_DEPTH": (
            defaults.dom_guardrails_entry_min_total_depth
        ),
        "STRATEGY_DOM_GUARDRAILS_MANUAL_ENABLED": defaults.dom_guardrails_manual_enabled,
        "STRATEGY_DOM_GUARDRAILS_MANUAL_COOLDOWN_SECONDS": (
            defaults.dom_guardrails_manual_cooldown_seconds
        ),
        "STRATEGY_DOM_GUARDRAILS_POST_EXIT_COOLDOWN_SECONDS": (
            defaults.dom_guardrails_post_exit_cooldown_seconds
        ),
        "STRATEGY_DOM_GUARDRAILS_DATA_QUALITY_ENABLED": (
            defaults.dom_guardrails_data_quality_enabled
        ),
        "STRATEGY_DOM_GUARDRAILS_BLOCK_ON_DQ_RED": (
            defaults.dom_guardrails_block_on_data_quality_red
        ),
        "STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_ENABLED": (
            defaults.dom_guardrails_adaptive_sltp_enabled
        ),
        "STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_K_SL": (
            defaults.dom_guardrails_adaptive_sltp_k_sl
        ),
        "STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MIN_SL_TICKS": (
            defaults.dom_guardrails_adaptive_sltp_min_sl_ticks
        ),
        "STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MAX_SL_TICKS": (
            defaults.dom_guardrails_adaptive_sltp_max_sl_ticks
        ),
        "STRATEGY_DOM_GUARDRAILS_ADAPTIVE_RR": defaults.dom_guardrails_adaptive_rr,
        "STRATEGY_DOM_GUARDRAILS_PROGRESS_ENABLED": (
            defaults.dom_guardrails_progress_enabled
        ),
        "STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_HOLD_SECONDS": (
            defaults.dom_guardrails_progress_min_hold_seconds
        ),
        "STRATEGY_DOM_GUARDRAILS_PROGRESS_GRACE_SECONDS": (
            defaults.dom_guardrails_progress_grace_seconds
        ),
        "STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_TICKS": (
            defaults.dom_guardrails_progress_min_ticks
        ),
        "STRATEGY_DOM_GUARDRAILS_PROGRESS_MAX_HOLD_SECONDS": (
            defaults.dom_guardrails_progress_max_hold_seconds
        ),
        "STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_ENABLED": (
            defaults.dom_guardrails_partial_tp_enabled
        ),
        "STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_LEVELS_R": ",".join(
            str(value) for value in defaults.dom_guardrails_partial_tp_levels_r
        ),
        "STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_FRACTIONS": ",".join(
            str(value) for value in defaults.dom_guardrails_partial_tp_fractions
        ),
        "STRATEGY_DOM_GUARDRAILS_INTENT_ENABLED": (
            defaults.dom_guardrails_intent_enabled
        ),
        "STRATEGY_RISK_SERVICE_NAME": defaults.risk_service_name,
        "STRATEGY_MARKET_DATA_SERVICE_NAME": defaults.market_data_service_name,
        "STRATEGY_ACCOUNT_SERVICE_NAME": defaults.account_service_name,
        "STRATEGY_SCREENER_RESULTS_CHANNEL": defaults.screener_results_channel,
        "STRATEGY_SCREENER_METADATA_CACHE_PATH": defaults.screener_metadata_cache_path,
        "STRATEGY_SCREENER_SCAN_CODE": defaults.screener_defaults.scan_code,
        "STRATEGY_SCREENER_LOCATION_CODE": defaults.screener_defaults.location_code,
        "STRATEGY_SCREENER_INSTRUMENT": defaults.screener_defaults.instrument,
        "STRATEGY_SCREENER_SELECTION_LIMIT": defaults.screener_defaults.selection_limit,
        "STRATEGY_PREDICTIVE_RESULT_CHANNEL": defaults.predictive.result_channel,
        "STRATEGY_PREDICTIVE_ACTIVATION_CHANNEL": defaults.predictive.activation_channel,
        "STRATEGY_PREDICTIVE_MODEL_NAME": defaults.predictive.model_name,
        "STRATEGY_PREDICTIVE_FUSION_STRATEGY": (
            defaults.predictive.fusion_defaults.strategy
        ),
        "STRATEGY_PREDICTIVE_FUSION_NEWS_WEIGHT": (
            defaults.predictive.fusion_defaults.news_weight
        ),
        "STRATEGY_PREDICTIVE_FUSION_CONFIDENCE_THRESHOLD": (
            defaults.predictive.fusion_defaults.confidence_threshold
        ),
        "STRATEGY_PREDICTIVE_FUSION_ENABLE_NEWS_FEATURES": (
            defaults.predictive.fusion_defaults.enable_news_features
        ),
        "STRATEGY_PREDICTIVE_FUSION_NEWS_MODEL_VERSION": (
            defaults.predictive.fusion_defaults.news_model_version
        ),
        "STRATEGY_THRESHOLD_MODEL_ENDPOINT": defaults.threshold_model_endpoint,
        "STRATEGY_THRESHOLD_MODEL_TIMEOUT_SECONDS": (
            defaults.threshold_model_timeout_seconds
        ),
        "STRATEGY_THRESHOLD_MODEL_AUTH_TOKEN": defaults.threshold_model_auth_token,
    }

    if defaults.market_data_rest_instruments:
        baseline["STRATEGY_MARKET_DATA_SYMBOLS"] = ",".join(
            f"{symbol}:{timeframe}" if timeframe else symbol
            for symbol, timeframe in defaults.market_data_rest_instruments
        )
    else:
        baseline["STRATEGY_MARKET_DATA_SYMBOLS"] = ""

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def _parse_symbol_timeframes(value: str | None) -> Tuple[Tuple[str, str | None], ...]:
    if not value:
        return tuple()

    parsed: list[Tuple[str, str | None]] = []
    for segment in value.split(","):
        token = segment.strip()
        if not token:
            continue
        if ":" in token:
            symbol_raw, timeframe_raw = token.split(":", 1)
            symbol = symbol_raw.strip().upper()
            timeframe = timeframe_raw.strip() or None
        else:
            symbol = token.strip().upper()
            timeframe = None
        if symbol:
            parsed.append((symbol, timeframe))
    return tuple(parsed)


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    normalised: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        normalised[key] = value if isinstance(value, str) else str(value)
    return normalised


def _build_strategy_env(env: Mapping[str, object] | None) -> dict[str, str]:
    baseline = load_strategy_example_defaults()
    explicit_env = _normalise_env(env)

    merged: dict[str, str] = dict(baseline)
    merged.update(explicit_env)
    
    # Resolve account channels from shared configuration
    account_channels = resolve_account_channels(merged)
    for key, value in account_channels.items():
        try:
            if value:
                merged[key] = value
        except Exception:
            pass
    
    return merged


def load_strategy_service_settings(
    env: Mapping[str, object] | None = None,
) -> StrategyServiceSettings:
    """Load :class:`StrategyServiceSettings` from environment variables."""

    env_map = _build_strategy_env(env)
    defaults = StrategyServiceSettings()

    app_name = env_map.get("STRATEGY_APP_NAME", defaults.app_name)
    version = env_map.get("STRATEGY_APP_VERSION", defaults.version)
    debug = _coerce_bool(env_map.get("STRATEGY_APP_DEBUG"), default=defaults.debug)

    docs_url = env_map.get("STRATEGY_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env_map.get("STRATEGY_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env_map.get("STRATEGY_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = _coerce_bool(
        env_map.get("STRATEGY_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = (
        _split_env_list(env_map.get("STRATEGY_CORS_ALLOW_ORIGINS"))
        or defaults.cors_allow_origins
    )
    cors_allow_methods = (
        _split_env_list(env_map.get("STRATEGY_CORS_ALLOW_METHODS"))
        or defaults.cors_allow_methods
    )
    cors_allow_headers = (
        _split_env_list(env_map.get("STRATEGY_CORS_ALLOW_HEADERS"))
        or defaults.cors_allow_headers
    )

    status_channel = env_map.get("STRATEGY_STATUS_CHANNEL", defaults.status_channel)
    metrics_channel = env_map.get("STRATEGY_METRICS_CHANNEL", defaults.metrics_channel)
    intent_channel = env_map.get("STRATEGY_INTENT_CHANNEL", defaults.intent_channel)
    audit_channel = env_map.get("STRATEGY_AUDIT_CHANNEL", defaults.audit_channel)
    intent_trader_roles = (
        _split_env_list(env_map.get("STRATEGY_INTENT_TRADER_ROLES"))
        or defaults.intent_trader_roles
    )
    intent_admin_roles = (
        _split_env_list(env_map.get("STRATEGY_INTENT_ADMIN_ROLES"))
        or defaults.intent_admin_roles
    )
    news_trade_signal_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_NEWS_TRADE_SIGNAL_CHANNEL",
            "NEWS_TRADE_SIGNAL_CHANNEL",
        )
    )
    if news_trade_signal_channel is None:
        news_trade_signal_channel = defaults.news_trade_signal_channel
    publish_status_events = _coerce_bool(
        env_map.get("STRATEGY_PUBLISH_STATUS_EVENTS"),
        default=defaults.publish_status_events,
    )
    publish_metric_events = _coerce_bool(
        env_map.get("STRATEGY_PUBLISH_METRIC_EVENTS"),
        default=defaults.publish_metric_events,
    )
    metrics_refresh_interval = _coerce_float(
        env_map.get("STRATEGY_METRICS_REFRESH_INTERVAL"),
        default=defaults.metrics_refresh_interval,
    )
    performance_periods = (
        _split_env_list(env_map.get("STRATEGY_PERFORMANCE_PERIODS"))
        or defaults.performance_periods
    )
    market_timezone = _coerce_optional_str(
        env_map.get("STRATEGY_MARKET_TIMEZONE")
    ) or defaults.market_timezone
    strategy_source_dir = env_map.get(
        "STRATEGY_SOURCE_DIR",
        defaults.strategy_source_dir,
    )
    strategy_package = env_map.get(
        "STRATEGY_PACKAGE",
        defaults.strategy_package,
    )
    market_data_channel_prefix = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_MARKET_DATA_CHANNEL_PREFIX",
            "MARKET_DATA_REDIS_CHANNEL_PREFIX",
        )
    )
    if market_data_channel_prefix is None:
        market_data_channel_prefix = defaults.market_data_channel_prefix
    market_data_dom_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_MARKET_DATA_DOM_CHANNEL",
            "MARKET_DATA_REDIS_DOM_CHANNEL",
        )
    )
    if market_data_dom_channel is None:
        market_data_dom_channel = defaults.market_data_dom_channel
    market_data_ticker_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_MARKET_DATA_TICKER_CHANNEL",
            "MARKET_DATA_REDIS_TICKER_CHANNEL",
        )
    )
    if market_data_ticker_channel is None:
        market_data_ticker_channel = defaults.market_data_ticker_channel
    market_data_bar_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_MARKET_DATA_BAR_CHANNEL",
            "MARKET_DATA_REDIS_BAR_CHANNEL",
        )
    )
    if market_data_bar_channel is None:
        market_data_bar_channel = defaults.market_data_bar_channel
    market_data_rest_base_url_raw = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_MARKET_DATA_BASE_URL",
            "MARKET_DATA_BASE_URL",
            "MARKET_DATA_SERVICE_URL",
        )
    )
    if market_data_rest_base_url_raw is None:
        market_data_rest_base_url_raw = defaults.market_data_rest_base_url
    market_data_rest_base_url = (
        market_data_rest_base_url_raw.rstrip("/") if market_data_rest_base_url_raw else None
    )
    market_data_rest_timeout_raw = env_map.get("STRATEGY_MARKET_DATA_TIMEOUT")
    market_data_rest_timeout = _coerce_optional_float(
        market_data_rest_timeout_raw,
        default=defaults.market_data_rest_timeout,
    )
    if market_data_rest_timeout is None:
        market_data_rest_timeout = defaults.market_data_rest_timeout
    market_data_rest_instruments = (
        _parse_symbol_timeframes(env_map.get("STRATEGY_MARKET_DATA_SYMBOLS"))
        or defaults.market_data_rest_instruments
    )
    dom_throttle_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_DOM_THROTTLE_SECONDS"),
        default=defaults.market_data_dom_throttle_seconds,
    )
    ticker_throttle_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_TICKER_THROTTLE_SECONDS"),
        default=defaults.market_data_ticker_throttle_seconds,
    )
    bar_throttle_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_BAR_THROTTLE_SECONDS"),
        default=defaults.market_data_bar_throttle_seconds,
    )
    retry_interval = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_RETRY_INTERVAL"),
        default=defaults.market_data_retry_interval_seconds,
    )
    schedule_sync_interval = _coerce_optional_float(
        env_map.get("STRATEGY_SCHEDULE_SYNC_INTERVAL_SECONDS"),
        default=defaults.strategy_schedule_sync_interval_seconds,
    )
    supervisor_interval = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_STREAM_SUPERVISOR_INTERVAL"),
        default=defaults.market_data_stream_supervisor_interval_seconds,
    )
    inactivity_threshold = _coerce_optional_float(
        env_map.get("STRATEGY_MARKET_DATA_INACTIVITY_THRESHOLD_SECONDS"),
        default=defaults.market_data_inactivity_threshold_seconds,
    )
    recovery_max_attempts = _coerce_int(
        env_map.get("STRATEGY_MARKET_DATA_RECOVERY_MAX_ATTEMPTS"),
        default=defaults.market_data_recovery_max_attempts,
    )
    pubsub_heartbeat = _coerce_optional_float(
        env_map.get("STRATEGY_PUBSUB_HEARTBEAT_INTERVAL_SECONDS"),
        default=defaults.pubsub_heartbeat_interval_seconds,
    )
    pubsub_idle_timeout = _coerce_optional_float(
        env_map.get("STRATEGY_PUBSUB_IDLE_TIMEOUT_SECONDS"),
        default=defaults.pubsub_idle_timeout_seconds,
    )
    orders_service_base_url_raw = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ORDERS_BASE_URL",
            "ORDERS_BASE_URL",
            "ORDERS_SERVICE_URL",
        )
    )
    if orders_service_base_url_raw is None:
        orders_service_base_url_raw = defaults.orders_service_base_url
    orders_service_base_url = (
        orders_service_base_url_raw.rstrip("/") if orders_service_base_url_raw else None
    )
    orders_service_timeout = _coerce_optional_float(
        env_map.get("STRATEGY_ORDERS_TIMEOUT"),
        default=defaults.orders_service_timeout,
    )
    if orders_service_timeout is None or orders_service_timeout <= 0:
        orders_service_timeout = defaults.orders_service_timeout
    orders_channel_prefix = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ORDERS_CHANNEL_PREFIX",
            "ORDERS_REDIS_CHANNEL_PREFIX",
        )
    )
    if orders_channel_prefix is None:
        orders_channel_prefix = defaults.orders_channel_prefix
    orders_status_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ORDERS_STATUS_CHANNEL",
            "ORDERS_REDIS_STATUS_CHANNEL",
        )
    )
    if not orders_status_channel:
        orders_status_channel = defaults.orders_status_channel
    orders_fill_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ORDERS_FILL_CHANNEL",
            "ORDERS_REDIS_FILL_CHANNEL",
        )
    )
    if not orders_fill_channel:
        orders_fill_channel = defaults.orders_fill_channel

    account_service_base_url_raw = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ACCOUNT_BASE_URL",
            "ACCOUNT_BASE_URL",
            "ACCOUNT_SERVICE_URL",
        )
    )
    if account_service_base_url_raw is None:
        account_service_base_url_raw = (
            defaults.account_service_base_url or "http://127.0.0.1:8100"
        )
    account_service_base_url = (
        account_service_base_url_raw.rstrip("/")
        if account_service_base_url_raw
        else None
    )
    account_service_timeout = _coerce_optional_float(
        _select_env_value(
            env_map,
            "STRATEGY_ACCOUNT_TIMEOUT",
            "ACCOUNT_TIMEOUT",
            "ACCOUNT_SERVICE_TIMEOUT",
        ),
        default=defaults.account_service_timeout,
    )
    if account_service_timeout is None or account_service_timeout <= 0:
        account_service_timeout = defaults.account_service_timeout

    # Account channel configuration
    account_channel_prefix = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ACCOUNT_CHANNEL_PREFIX",
            "ACCOUNT_REDIS_CHANNEL_PREFIX",
        )
    )
    if account_channel_prefix is None:
        account_channel_prefix = defaults.account_channel_prefix
    account_positions_channel = _coerce_optional_str(
        _select_env_value(
            env_map,
            "STRATEGY_ACCOUNT_POSITIONS_CHANNEL",
            "ACCOUNT_REDIS_POSITIONS_CHANNEL",
        )
    )
    if not account_positions_channel:
        account_positions_channel = defaults.account_positions_channel

    exit_cooldown_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_EXIT_COOLDOWN_SECONDS"),
        default=defaults.exit_cooldown_seconds,
    )
    if exit_cooldown_seconds is None or exit_cooldown_seconds <= 0:
        exit_cooldown_seconds = defaults.exit_cooldown_seconds
    reverse_signal_min_hold_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_REVERSE_SIGNAL_MIN_HOLD_SECONDS"),
        default=defaults.reverse_signal_min_hold_seconds,
    )
    if reverse_signal_min_hold_seconds is None or reverse_signal_min_hold_seconds < 0:
        reverse_signal_min_hold_seconds = defaults.reverse_signal_min_hold_seconds
    exit_position_epsilon = _coerce_optional_float(
        env_map.get("STRATEGY_EXIT_POSITION_EPSILON"),
        default=defaults.exit_position_epsilon,
    )
    if exit_position_epsilon is None or exit_position_epsilon <= 0:
        exit_position_epsilon = defaults.exit_position_epsilon
    dom_guardrails_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ENABLED"),
        default=defaults.dom_guardrails_enabled,
    )
    dom_guardrails_entry_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ENTRY_ENABLED"),
        default=defaults.dom_guardrails_entry_enabled,
    )
    dom_guardrails_entry_timezone = (
        _coerce_optional_str(env_map.get("STRATEGY_DOM_GUARDRAILS_ENTRY_TIMEZONE"))
        or defaults.dom_guardrails_entry_timezone
    )
    dom_guardrails_entry_allowed_windows = _split_env_list(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ENTRY_WINDOWS")
    ) or defaults.dom_guardrails_entry_allowed_windows
    dom_guardrails_entry_min_vol_ticks = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_MIN_ENTRY_VOL_TICKS"),
        default=defaults.dom_guardrails_entry_min_vol_ticks,
    )
    dom_guardrails_entry_max_spread_ticks = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_MAX_SPREAD_TICKS"),
        default=defaults.dom_guardrails_entry_max_spread_ticks,
    )
    dom_guardrails_entry_min_total_depth = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_MIN_TOTAL_DEPTH"),
        default=defaults.dom_guardrails_entry_min_total_depth,
    )
    dom_guardrails_manual_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_MANUAL_ENABLED"),
        default=defaults.dom_guardrails_manual_enabled,
    )
    dom_guardrails_manual_cooldown_seconds = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_MANUAL_COOLDOWN_SECONDS"),
        default=defaults.dom_guardrails_manual_cooldown_seconds,
    )
    dom_guardrails_post_exit_cooldown_seconds = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_POST_EXIT_COOLDOWN_SECONDS"),
        default=defaults.dom_guardrails_post_exit_cooldown_seconds,
    )
    dom_guardrails_data_quality_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_DATA_QUALITY_ENABLED"),
        default=defaults.dom_guardrails_data_quality_enabled,
    )
    dom_guardrails_block_on_data_quality_red = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_BLOCK_ON_DQ_RED"),
        default=defaults.dom_guardrails_block_on_data_quality_red,
    )
    dom_guardrails_adaptive_sltp_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_ENABLED"),
        default=defaults.dom_guardrails_adaptive_sltp_enabled,
    )
    dom_guardrails_adaptive_sltp_k_sl = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_K_SL"),
        default=defaults.dom_guardrails_adaptive_sltp_k_sl,
    )
    dom_guardrails_adaptive_sltp_min_sl_ticks = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MIN_SL_TICKS"),
        default=defaults.dom_guardrails_adaptive_sltp_min_sl_ticks,
    )
    dom_guardrails_adaptive_sltp_max_sl_ticks = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ADAPTIVE_SLTP_MAX_SL_TICKS"),
        default=defaults.dom_guardrails_adaptive_sltp_max_sl_ticks,
    )
    dom_guardrails_adaptive_rr = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_ADAPTIVE_RR"),
        default=defaults.dom_guardrails_adaptive_rr,
    )
    dom_guardrails_progress_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PROGRESS_ENABLED"),
        default=defaults.dom_guardrails_progress_enabled,
    )
    dom_guardrails_progress_min_hold_seconds = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_HOLD_SECONDS"),
        default=defaults.dom_guardrails_progress_min_hold_seconds,
    )
    dom_guardrails_progress_grace_seconds = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PROGRESS_GRACE_SECONDS"),
        default=defaults.dom_guardrails_progress_grace_seconds,
    )
    dom_guardrails_progress_min_ticks = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PROGRESS_MIN_TICKS"),
        default=defaults.dom_guardrails_progress_min_ticks,
    )
    dom_guardrails_progress_max_hold_seconds = _coerce_float(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PROGRESS_MAX_HOLD_SECONDS"),
        default=defaults.dom_guardrails_progress_max_hold_seconds,
    )
    dom_guardrails_partial_tp_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_ENABLED"),
        default=defaults.dom_guardrails_partial_tp_enabled,
    )
    dom_guardrails_partial_tp_levels_r = _split_env_float_list(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_LEVELS_R")
    ) or defaults.dom_guardrails_partial_tp_levels_r
    dom_guardrails_partial_tp_fractions = _split_env_float_list(
        env_map.get("STRATEGY_DOM_GUARDRAILS_PARTIAL_TP_FRACTIONS")
    ) or defaults.dom_guardrails_partial_tp_fractions
    dom_guardrails_intent_enabled = _coerce_bool(
        env_map.get("STRATEGY_DOM_GUARDRAILS_INTENT_ENABLED"),
        default=defaults.dom_guardrails_intent_enabled,
    )

    service_registry_enabled = _coerce_bool(
        env_map.get("STRATEGY_SERVICE_REGISTRY_ENABLED"),
        default=defaults.service_registry_enabled,
    )
    service_registry_name = env_map.get(
        "STRATEGY_SERVICE_REGISTRY_NAME", defaults.service_registry_name
    )
    service_registry_scheme = env_map.get(
        "STRATEGY_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
    )
    service_registry_host = env_map.get(
        "STRATEGY_SERVICE_REGISTRY_HOST", defaults.service_registry_host
    )
    service_registry_port = _coerce_int(
        env_map.get("STRATEGY_SERVICE_REGISTRY_PORT"),
        default=defaults.service_registry_port,
    )
    service_registry_url = (
        env_map.get(
            "STRATEGY_SERVICE_REGISTRY_URL", defaults.service_registry_url or ""
        )
        or None
    )
    service_registry_key = env_map.get(
        "STRATEGY_SERVICE_REGISTRY_KEY", defaults.service_registry_key
    )
    service_registry_heartbeat = _coerce_float(
        env_map.get("STRATEGY_SERVICE_REGISTRY_HEARTBEAT"),
        default=defaults.service_registry_heartbeat,
    )
    service_registry_registration_attempts = _coerce_int(
        env_map.get("STRATEGY_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS"),
        default=defaults.service_registry_registration_attempts,
    )
    service_registry_restart_mode = (
        env_map.get(
            "STRATEGY_SERVICE_REGISTRY_RESTART_MODE",
            defaults.service_registry_restart_mode or "",
        )
        or None
    )
    service_registry_docker_container = (
        env_map.get(
            "STRATEGY_SERVICE_REGISTRY_DOCKER_CONTAINER",
            defaults.service_registry_docker_container or "",
        )
        or None
    )
    service_registry_docker_host = (
        env_map.get(
            "STRATEGY_SERVICE_REGISTRY_DOCKER_HOST",
            defaults.service_registry_docker_host or "",
        )
        or None
    )
    service_discovery_enabled = _coerce_bool(
        env_map.get("STRATEGY_SERVICE_DISCOVERY_ENABLED"),
        default=defaults.service_discovery_enabled,
    )
    service_discovery_registry_key = env_map.get(
        "STRATEGY_SERVICE_DISCOVERY_REGISTRY_KEY",
        defaults.service_discovery_registry_key,
    )
    orders_service_name = env_map.get(
        "STRATEGY_ORDERS_SERVICE_NAME", defaults.orders_service_name
    )
    risk_service_name = env_map.get(
        "STRATEGY_RISK_SERVICE_NAME", defaults.risk_service_name
    )
    market_data_service_name = env_map.get(
        "STRATEGY_MARKET_DATA_SERVICE_NAME", defaults.market_data_service_name
    )
    account_service_name = env_map.get(
        "STRATEGY_ACCOUNT_SERVICE_NAME", defaults.account_service_name
    )

    screener_defaults = defaults.screener_defaults
    screener_scan_code = _coerce_optional_str(
        env_map.get("STRATEGY_SCREENER_SCAN_CODE")
    ) or screener_defaults.scan_code
    screener_location_code = _coerce_optional_str(
        env_map.get("STRATEGY_SCREENER_LOCATION_CODE")
    ) or screener_defaults.location_code
    screener_instrument = _coerce_optional_str(
        env_map.get("STRATEGY_SCREENER_INSTRUMENT")
    ) or screener_defaults.instrument
    screener_selection_limit = _coerce_int(
        env_map.get("STRATEGY_SCREENER_SELECTION_LIMIT"),
        default=screener_defaults.selection_limit,
    )
    screener_results_channel = _coerce_optional_str(
        env_map.get("STRATEGY_SCREENER_RESULTS_CHANNEL")
    ) or defaults.screener_results_channel
    screener_metadata_cache_path_value = _coerce_optional_str(
        env_map.get("STRATEGY_SCREENER_METADATA_CACHE_PATH")
    )
    if screener_metadata_cache_path_value:
        screener_metadata_cache_path = str(
            Path(screener_metadata_cache_path_value).expanduser()
        )
    else:
        default_cache_path = defaults.screener_metadata_cache_path
        screener_metadata_cache_path = (
            str(Path(default_cache_path).expanduser())
            if default_cache_path
            else None
        )

    predictive_settings = _build_predictive_settings(env_map, defaults.predictive)

    threshold_model_endpoint = _coerce_optional_str(
        env_map.get("STRATEGY_THRESHOLD_MODEL_ENDPOINT")
    ) or defaults.threshold_model_endpoint
    threshold_model_timeout_seconds = _coerce_optional_float(
        env_map.get("STRATEGY_THRESHOLD_MODEL_TIMEOUT_SECONDS"),
        default=defaults.threshold_model_timeout_seconds,
    )
    if threshold_model_timeout_seconds is None:
        threshold_model_timeout_seconds = defaults.threshold_model_timeout_seconds
    threshold_model_auth_token = _coerce_optional_str(
        env_map.get("STRATEGY_THRESHOLD_MODEL_AUTH_TOKEN")
    ) or defaults.threshold_model_auth_token

    return StrategyServiceSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_allow_origins,
        cors_allow_methods=cors_allow_methods,
        cors_allow_headers=cors_allow_headers,
        request_id_header=env_map.get(
            "STRATEGY_REQUEST_ID_HEADER", defaults.request_id_header
        ),
        status_channel=status_channel,
        metrics_channel=metrics_channel,
        intent_channel=intent_channel,
        audit_channel=audit_channel,
        intent_trader_roles=intent_trader_roles,
        intent_admin_roles=intent_admin_roles,
        news_trade_signal_channel=news_trade_signal_channel,
        publish_status_events=publish_status_events,
        publish_metric_events=publish_metric_events,
        metrics_refresh_interval=metrics_refresh_interval,
        performance_periods=performance_periods,
        market_timezone=market_timezone,
        strategy_source_dir=strategy_source_dir,
        strategy_package=strategy_package,
        screener_results_channel=screener_results_channel,
        screener_metadata_cache_path=screener_metadata_cache_path,
        market_data_channel_prefix=market_data_channel_prefix,
        market_data_dom_channel=market_data_dom_channel,
        market_data_ticker_channel=market_data_ticker_channel,
        market_data_bar_channel=market_data_bar_channel,
        market_data_rest_base_url=market_data_rest_base_url,
        market_data_rest_timeout=market_data_rest_timeout,
        market_data_rest_instruments=market_data_rest_instruments,
        market_data_dom_throttle_seconds=dom_throttle_seconds,
        market_data_ticker_throttle_seconds=ticker_throttle_seconds,
        market_data_bar_throttle_seconds=bar_throttle_seconds,
        market_data_retry_interval_seconds=retry_interval,
        strategy_schedule_sync_interval_seconds=schedule_sync_interval,
        market_data_stream_supervisor_interval_seconds=supervisor_interval,
        market_data_inactivity_threshold_seconds=inactivity_threshold,
        market_data_recovery_max_attempts=recovery_max_attempts,
        pubsub_heartbeat_interval_seconds=pubsub_heartbeat,
        pubsub_idle_timeout_seconds=pubsub_idle_timeout,
        orders_service_base_url=orders_service_base_url,
        orders_service_timeout=orders_service_timeout,
        orders_channel_prefix=orders_channel_prefix,
        orders_status_channel=orders_status_channel,
        orders_fill_channel=orders_fill_channel,
        account_service_base_url=account_service_base_url,
        account_service_timeout=account_service_timeout,
        account_channel_prefix=account_channel_prefix,
        account_positions_channel=account_positions_channel,
        exit_cooldown_seconds=exit_cooldown_seconds,
        reverse_signal_min_hold_seconds=reverse_signal_min_hold_seconds,
        exit_position_epsilon=exit_position_epsilon,
        dom_guardrails_enabled=dom_guardrails_enabled,
        dom_guardrails_entry_enabled=dom_guardrails_entry_enabled,
        dom_guardrails_entry_timezone=dom_guardrails_entry_timezone,
        dom_guardrails_entry_allowed_windows=dom_guardrails_entry_allowed_windows,
        dom_guardrails_entry_min_vol_ticks=dom_guardrails_entry_min_vol_ticks,
        dom_guardrails_entry_max_spread_ticks=dom_guardrails_entry_max_spread_ticks,
        dom_guardrails_entry_min_total_depth=dom_guardrails_entry_min_total_depth,
        dom_guardrails_manual_enabled=dom_guardrails_manual_enabled,
        dom_guardrails_manual_cooldown_seconds=dom_guardrails_manual_cooldown_seconds,
        dom_guardrails_post_exit_cooldown_seconds=dom_guardrails_post_exit_cooldown_seconds,
        dom_guardrails_data_quality_enabled=dom_guardrails_data_quality_enabled,
        dom_guardrails_block_on_data_quality_red=dom_guardrails_block_on_data_quality_red,
        dom_guardrails_adaptive_sltp_enabled=dom_guardrails_adaptive_sltp_enabled,
        dom_guardrails_adaptive_sltp_k_sl=dom_guardrails_adaptive_sltp_k_sl,
        dom_guardrails_adaptive_sltp_min_sl_ticks=dom_guardrails_adaptive_sltp_min_sl_ticks,
        dom_guardrails_adaptive_sltp_max_sl_ticks=dom_guardrails_adaptive_sltp_max_sl_ticks,
        dom_guardrails_adaptive_rr=dom_guardrails_adaptive_rr,
        dom_guardrails_progress_enabled=dom_guardrails_progress_enabled,
        dom_guardrails_progress_min_hold_seconds=dom_guardrails_progress_min_hold_seconds,
        dom_guardrails_progress_grace_seconds=dom_guardrails_progress_grace_seconds,
        dom_guardrails_progress_min_ticks=dom_guardrails_progress_min_ticks,
        dom_guardrails_progress_max_hold_seconds=dom_guardrails_progress_max_hold_seconds,
        dom_guardrails_partial_tp_enabled=dom_guardrails_partial_tp_enabled,
        dom_guardrails_partial_tp_levels_r=dom_guardrails_partial_tp_levels_r,
        dom_guardrails_partial_tp_fractions=dom_guardrails_partial_tp_fractions,
        dom_guardrails_intent_enabled=dom_guardrails_intent_enabled,
        service_registry_enabled=service_registry_enabled,
        service_registry_name=service_registry_name,
        service_registry_scheme=service_registry_scheme,
        service_registry_host=service_registry_host,
        service_registry_port=service_registry_port,
        service_registry_url=service_registry_url,
        service_registry_key=service_registry_key,
        service_registry_heartbeat=service_registry_heartbeat,
        service_registry_registration_attempts=service_registry_registration_attempts,
        service_registry_restart_mode=service_registry_restart_mode,
        service_registry_docker_container=service_registry_docker_container,
        service_registry_docker_host=service_registry_docker_host,
        service_discovery_enabled=service_discovery_enabled,
        service_discovery_registry_key=service_discovery_registry_key,
        orders_service_name=orders_service_name,
        risk_service_name=risk_service_name,
        market_data_service_name=market_data_service_name,
        account_service_name=account_service_name,
        screener_defaults=ScreenerDefaults(
            scan_code=screener_scan_code,
            location_code=screener_location_code,
            instrument=screener_instrument,
            selection_limit=screener_selection_limit,
        ),
        predictive=predictive_settings,
        threshold_model_endpoint=threshold_model_endpoint,
        threshold_model_timeout_seconds=threshold_model_timeout_seconds,
        threshold_model_auth_token=threshold_model_auth_token,
    )
