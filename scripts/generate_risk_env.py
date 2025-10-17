#!/usr/bin/env python3
"""Generate an environment file for the Risk service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import (
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
)
from src.account.config import load_account_example_defaults, load_account_settings
from src.market_data.config import load_market_data_example_defaults
from src.risk.config import load_risk_settings
from src.risk_service.config import (
    load_risk_example_defaults,
    load_risk_service_settings,
)

from scripts.pubsub_channels import resolve_market_data_channels


TEMPLATE_PATH = ROOT_DIR / "config/risk_service.env.example"


def _serialise_cors(values: tuple[str, ...]) -> str:
    if not values:
        return "*"
    return ",".join(values)


def _serialise_metrics(values: tuple[str, ...]) -> str:
    if not values:
        return ""
    return ",".join(values)


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    template_defaults = load_env_file(TEMPLATE_PATH, keep_quotes=False)
    config: dict[str, str] = dict(template_values)

    env = dict(os.environ)
    project_env = load_env_file(ROOT_DIR / ".env", keep_quotes=False)
    base_defaults: dict[str, str] = {}
    base_defaults.update(load_risk_example_defaults())
    base_defaults.update(load_market_data_example_defaults())
    base_defaults.update(load_account_example_defaults())
    base_defaults.update(template_defaults)
    base_defaults.update(project_env)
    for key, value in base_defaults.items():
        if key not in env and value is not None and value != "":
            env[key] = value

    service_settings = load_risk_service_settings(env)
    engine_settings = load_risk_settings(env)
    market_channels = resolve_market_data_channels(env)
    account_settings = load_account_settings(env)

    shared_env = load_shared_env_values(
        (
            "LOG_DIR",
            "LOG_LEVEL",
            "LOG_STREAM",
            "REDIS_URL",
            "MARIADB_URL",
            "MARIADB_POOL_SIZE",
            "MARIADB_MAX_OVERFLOW",
            "MARIADB_POOL_RECYCLE",
            "IB_GATEWAY_HOST",
            "IB_GATEWAY_PORT",
            "IB_CLIENT_ID",
            "IB_CONNECT_TIMEOUT",
            "IB_READ_ONLY",
            "IB_ACCOUNT",
            "IB_MARKET_DATA_DEPTH_ROWS",
            "IB_MARKET_DATA_QUEUE_SIZE",
        ),
        keep_quotes=True,
        prefer_env=False,
    )
    market_env = load_shared_env_values(
        ("MARKET_DATA_SERVICE_URL", "MARKET_DATA_SERVICE_TIMEOUT")
    )
    market_data_base_url = (
        env.get("RISK_MARKET_DATA_BASE_URL")
        or market_env.get("MARKET_DATA_SERVICE_URL")
        or template_defaults.get("RISK_MARKET_DATA_BASE_URL", "")
    )
    market_data_timeout = (
        env.get("RISK_MARKET_DATA_TIMEOUT")
        or market_env.get("MARKET_DATA_SERVICE_TIMEOUT")
        or template_defaults.get("RISK_MARKET_DATA_TIMEOUT", "")
    )

    performance_metrics = _serialise_metrics(service_settings.performance_metric_keys)
    orders_base_url = (
        env.get("RISK_ORDERS_BASE_URL")
        or service_settings.orders_rest_base_url
        or template_defaults.get("RISK_ORDERS_BASE_URL", "")
    )
    orders_timeout = env.get("RISK_ORDERS_TIMEOUT") or str(service_settings.orders_rest_timeout)

    mariadb_echo = env.get("MARIADB_ECHO")
    if mariadb_echo is None:
        mariadb_echo = template_defaults.get("MARIADB_ECHO", "false")
    mariadb_echo_normalised = str(mariadb_echo).strip().lower()
    if mariadb_echo_normalised not in {"true", "false"}:
        mariadb_echo_normalised = "false"

    computed_values = {
        "RISK_APP_NAME": service_settings.app_name,
        "RISK_APP_VERSION": service_settings.version,
        "RISK_APP_DEBUG": service_settings.debug,
        "RISK_DOCS_URL": service_settings.docs_url or "/docs",
        "RISK_REDOC_URL": service_settings.redoc_url or "/docs",
        "RISK_OPENAPI_URL": service_settings.openapi_url,
        "RISK_REQUEST_ID_HEADER": service_settings.request_id_header,
        "RISK_CORS_ENABLED": service_settings.cors_enabled,
        "RISK_CORS_ALLOW_ORIGINS": _serialise_cors(service_settings.cors_allow_origins),
        "RISK_CORS_ALLOW_METHODS": _serialise_cors(service_settings.cors_allow_methods),
        "RISK_CORS_ALLOW_HEADERS": _serialise_cors(service_settings.cors_allow_headers),
        "RISK_ALERTS_CHANNEL": service_settings.alerts_channel,
        "RISK_METRICS_CHANNEL": service_settings.metrics_channel,
        "RISK_PUBLISH_METRICS": service_settings.publish_metrics,
        "RISK_EVENT_HISTORY_LIMIT": service_settings.event_history_limit,
        "RISK_PERFORMANCE_METRICS": performance_metrics,
        "RISK_ORDERS_CHANNEL_PREFIX": service_settings.orders_channel_prefix,
        "RISK_ORDERS_STATUS_CHANNEL": service_settings.orders_status_channel,
        "RISK_ORDERS_FILL_CHANNEL": service_settings.orders_fill_channel,
        "RISK_ORDERS_BASE_URL": orders_base_url,
        "RISK_ORDERS_TIMEOUT": orders_timeout,
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": market_channels[
            "MARKET_DATA_REDIS_CHANNEL_PREFIX"
        ],
        "MARKET_DATA_REDIS_DOM_CHANNEL": market_channels[
            "MARKET_DATA_REDIS_DOM_CHANNEL"
        ],
        "MARKET_DATA_REDIS_TICKER_CHANNEL": market_channels[
            "MARKET_DATA_REDIS_TICKER_CHANNEL"
        ],
        "MARKET_DATA_REDIS_BAR_CHANNEL": market_channels[
            "MARKET_DATA_REDIS_BAR_CHANNEL"
        ],
        "RISK_MARKET_DATA_BASE_URL": market_data_base_url,
        "RISK_MARKET_DATA_TIMEOUT": market_data_timeout,
        "ACCOUNT_REDIS_CHANNEL_PREFIX": account_settings.redis_channel_prefix,
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": account_settings.redis_positions_channel,
        "RISK_TRAILING_COOLDOWN": engine_settings.trailing_cooldown_seconds,
        "RISK_DEFAULT_REDUCE_FRACTION": engine_settings.default_reduce_fraction,
        "RISK_VIOLATION_EVENT_LEVEL": engine_settings.violation_event_level.value,
        "RISK_WARNING_EVENT_LEVEL": engine_settings.warning_event_level.value,
        "RISK_INFO_EVENT_LEVEL": engine_settings.info_event_level.value,
        "RISK_SERVICE_REGISTRY_ENABLED": service_settings.service_registry_enabled,
        "RISK_SERVICE_REGISTRY_NAME": service_settings.service_registry_name,
        "RISK_SERVICE_REGISTRY_SCHEME": service_settings.service_registry_scheme,
        "RISK_SERVICE_REGISTRY_HOST": service_settings.service_registry_host,
        "RISK_SERVICE_REGISTRY_PORT": service_settings.service_registry_port,
        "RISK_SERVICE_REGISTRY_URL": service_settings.service_registry_url or "",
        "RISK_SERVICE_REGISTRY_KEY": service_settings.service_registry_key,
        "RISK_SERVICE_REGISTRY_HEARTBEAT": service_settings.service_registry_heartbeat,
        "MARIADB_ECHO": mariadb_echo_normalised,
    }

    for key, value in computed_values.items():
        set_value_from_template(config, template_values, key, value)

    apply_overrides(config, shared_env)

    apply_root_env_overrides(config)

    return render_env_template(TEMPLATE_PATH, config)

    return (
        dedent(
            f"""
            # Risk service environment configuration
            # Generated from scripts/generate_risk_env.py
            #
            # Copy this file to `.env.risk` (或类似路径) 并根据部署环境调整变量。
            # 服务会读取这些变量构建 FastAPI、风险引擎参数及可选的 IB 客户端。
            # 参阅 docs/ib_service_client_template.md 与 docs/ib_connection_manager.md
            # 获取 IB 连接的详细说明。

            # FastAPI metadata
            RISK_APP_NAME="{service_settings.app_name}"
            RISK_APP_VERSION="{service_settings.version}"
            RISK_APP_DEBUG={str(service_settings.debug).lower()}
            RISK_DOCS_URL="{service_settings.docs_url or '/docs'}"
            RISK_REDOC_URL="{service_settings.redoc_url or '/docs'}"
            RISK_OPENAPI_URL="{service_settings.openapi_url}"

            # Request correlation
            RISK_REQUEST_ID_HEADER="{service_settings.request_id_header}"

            # CORS configuration
            RISK_CORS_ENABLED={str(service_settings.cors_enabled).lower()}
            RISK_CORS_ALLOW_ORIGINS={_serialise_cors(service_settings.cors_allow_origins)}
            RISK_CORS_ALLOW_METHODS={_serialise_cors(service_settings.cors_allow_methods)}
            RISK_CORS_ALLOW_HEADERS={_serialise_cors(service_settings.cors_allow_headers)}

            # Redis publish/subscribe channels
            RISK_ALERTS_CHANNEL="{service_settings.alerts_channel}"
            RISK_METRICS_CHANNEL="{service_settings.metrics_channel}"
            RISK_PUBLISH_METRICS={str(service_settings.publish_metrics).lower()}
            RISK_EVENT_HISTORY_LIMIT={service_settings.event_history_limit}
            RISK_PERFORMANCE_METRICS="{performance_metrics}"

            # Orders service integration
            RISK_ORDERS_CHANNEL_PREFIX="{service_settings.orders_channel_prefix}"
            RISK_ORDERS_STATUS_CHANNEL="{service_settings.orders_status_channel}"
            RISK_ORDERS_FILL_CHANNEL="{service_settings.orders_fill_channel}"
            RISK_ORDERS_BASE_URL="{orders_base_url}"
            RISK_ORDERS_TIMEOUT={orders_timeout}

            # Market data subscription channels (shared with strategy & market_data services)
            MARKET_DATA_REDIS_CHANNEL_PREFIX="{market_channels['MARKET_DATA_REDIS_CHANNEL_PREFIX']}"
            MARKET_DATA_REDIS_DOM_CHANNEL="{market_channels['MARKET_DATA_REDIS_DOM_CHANNEL']}"
            MARKET_DATA_REDIS_TICKER_CHANNEL="{market_channels['MARKET_DATA_REDIS_TICKER_CHANNEL']}"
            MARKET_DATA_REDIS_BAR_CHANNEL="{market_channels['MARKET_DATA_REDIS_BAR_CHANNEL']}"

            # Market data service client (defaults to MARKET_DATA_SERVICE_* from the root `.env`)
            RISK_MARKET_DATA_BASE_URL="{market_data_base_url}"
            RISK_MARKET_DATA_TIMEOUT={market_data_timeout}

            # Account position subscription channel
            ACCOUNT_REDIS_CHANNEL_PREFIX="{account_settings.redis_channel_prefix}"
            ACCOUNT_REDIS_POSITIONS_CHANNEL="{account_settings.redis_positions_channel}"

            # Risk engine tuning
            RISK_TRAILING_COOLDOWN={engine_settings.trailing_cooldown_seconds}
            RISK_DEFAULT_REDUCE_FRACTION={engine_settings.default_reduce_fraction}
            RISK_VIOLATION_EVENT_LEVEL="{engine_settings.violation_event_level.value}"
            RISK_WARNING_EVENT_LEVEL="{engine_settings.warning_event_level.value}"
            RISK_INFO_EVENT_LEVEL="{engine_settings.info_event_level.value}"

            # Service discovery registration
            RISK_SERVICE_REGISTRY_ENABLED={str(service_settings.service_registry_enabled).lower()}
            RISK_SERVICE_REGISTRY_NAME="{service_settings.service_registry_name}"
            RISK_SERVICE_REGISTRY_SCHEME="{service_settings.service_registry_scheme}"
            RISK_SERVICE_REGISTRY_HOST="{service_settings.service_registry_host}"
            RISK_SERVICE_REGISTRY_PORT={service_settings.service_registry_port}
            RISK_SERVICE_REGISTRY_URL="{service_settings.service_registry_url or ''}"
            RISK_SERVICE_REGISTRY_KEY="{service_settings.service_registry_key}"
            RISK_SERVICE_REGISTRY_HEARTBEAT={service_settings.service_registry_heartbeat}

            # Logging configuration
            LOG_DIR={log_dir}
            LOG_LEVEL={log_level}
            LOG_STREAM={log_stream}

            # Shared directories
            DATA_DIR=data

            # Shared Redis connection
            REDIS_URL={redis_url}

            # MariaDB connection (inherits values from the root `.env`)
            MARIADB_URL={mariadb_url}
            MARIADB_POOL_SIZE={mariadb_pool_size}
            MARIADB_MAX_OVERFLOW={mariadb_max_overflow}
            MARIADB_POOL_RECYCLE={mariadb_pool_recycle}
            MARIADB_ECHO={mariadb_echo}

            # IB Gateway connection (optional, see docs/ib_connection_manager.md)
            IB_GATEWAY_HOST={ib_settings.host}
            IB_GATEWAY_PORT={ib_settings.port}
            IB_CLIENT_ID={ib_settings.client_id}
            IB_CONNECT_TIMEOUT={ib_settings.connect_timeout}
            IB_READ_ONLY={str(ib_settings.read_only).lower()}
            IB_ACCOUNT="{ib_settings.account or ''}"
            IB_MARKET_DATA_DEPTH_ROWS={ib_settings.market_data_depth_rows}
            IB_MARKET_DATA_QUEUE_SIZE={ib_settings.market_data_queue_size}
            """
        ).strip()
        + "\n"
    )


def generate_risk_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    content = _default_content()
    path.write_text(content, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/risk_service.env"),
        help="Path to the environment file to generate (default: config/risk_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_risk_env(args.output, overwrite=args.overwrite)
    print(f"Generated risk service environment file at: {path}")


if __name__ == "__main__":
    main()
