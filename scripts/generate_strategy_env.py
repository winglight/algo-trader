#!/usr/bin/env python3
"""Generate an environment file for the Strategy service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from textwrap import dedent

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import load_shared_env_values
from src.ib.config import IBGatewaySettings
from src.strategy_service.config import load_strategy_service_settings

from scripts.pubsub_channels import resolve_market_data_channels


def _serialise_cors(values: tuple[str, ...]) -> str:
    if not values:
        return "*"
    return ",".join(values)


def _serialise_periods(values: tuple[str, ...]) -> str:
    if not values:
        return "day,week,month,all"
    return ",".join(values)


def _serialise_instruments(values: tuple[tuple[str, str | None], ...]) -> str:
    if not values:
        return ""
    formatted: list[str] = []
    for symbol, timeframe in values:
        if timeframe:
            formatted.append(f"{symbol}:{timeframe}")
        else:
            formatted.append(symbol)
    return ",".join(formatted)


def _default_content() -> str:
    env = dict(os.environ)

    service_settings = load_strategy_service_settings(env)
    market_channels = resolve_market_data_channels(env)

    shared_env = load_shared_env_values()
    shared_env_with_quotes = load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )
    shared_orders_env = load_shared_env_values(
        (
            "ORDERS_SERVICE_URL",
            "ORDERS_SERVICE_TIMEOUT",
            "ORDERS_REDIS_CHANNEL_PREFIX",
            "ORDERS_REDIS_STATUS_CHANNEL",
            "ORDERS_REDIS_FILL_CHANNEL",
        ),
        prefer_env=True,
    )
    redis_url = shared_env["REDIS_URL"]
    log_dir = shared_env.get("LOG_DIR", "logs")
    log_level = shared_env.get("LOG_LEVEL", "INFO") or "INFO"
    log_stream = shared_env.get("LOG_STREAM", "1") or "1"
    mariadb_url = env.get("MARIADB_URL") or shared_env_with_quotes["MARIADB_URL"]
    mariadb_pool_size = env.get("MARIADB_POOL_SIZE", "5")
    mariadb_max_overflow = env.get("MARIADB_MAX_OVERFLOW", "10")
    mariadb_pool_recycle = env.get("MARIADB_POOL_RECYCLE", "1800")
    mariadb_echo = env.get("MARIADB_ECHO", "false").strip().lower()
    if mariadb_echo not in {"true", "false"}:
        mariadb_echo = "false"

    base_ib = IBGatewaySettings()
    ib_host = shared_env["IB_GATEWAY_HOST"] or base_ib.host
    try:
        ib_port = int(shared_env["IB_GATEWAY_PORT"])
    except (TypeError, ValueError):
        ib_port = base_ib.port
    ib_settings = IBGatewaySettings(host=ib_host, port=ib_port)

    performance_periods = _serialise_periods(service_settings.performance_periods)

    strategy_orders_base_url = (
        (shared_orders_env.get("ORDERS_SERVICE_URL") or "").strip()
        or (service_settings.orders_service_base_url or "")
    )
    strategy_orders_timeout = (shared_orders_env.get("ORDERS_SERVICE_TIMEOUT") or "").strip()
    if not strategy_orders_timeout:
        strategy_orders_timeout = str(service_settings.orders_service_timeout)

    strategy_orders_channel_prefix = (
        shared_orders_env.get("ORDERS_REDIS_CHANNEL_PREFIX") or ""
    ).strip()
    if not strategy_orders_channel_prefix:
        strategy_orders_channel_prefix = service_settings.orders_channel_prefix

    strategy_orders_status_channel = (
        shared_orders_env.get("ORDERS_REDIS_STATUS_CHANNEL") or ""
    ).strip()
    if not strategy_orders_status_channel:
        strategy_orders_status_channel = service_settings.orders_status_channel

    strategy_orders_fill_channel = (
        shared_orders_env.get("ORDERS_REDIS_FILL_CHANNEL") or ""
    ).strip()
    if not strategy_orders_fill_channel:
        strategy_orders_fill_channel = service_settings.orders_fill_channel

    market_data_symbols = _serialise_instruments(
        service_settings.market_data_rest_instruments
    )
    market_data_base_url = service_settings.market_data_rest_base_url or ""
    market_data_timeout = service_settings.market_data_rest_timeout
    dom_throttle = service_settings.market_data_dom_throttle_seconds
    ticker_throttle = service_settings.market_data_ticker_throttle_seconds
    bar_throttle = service_settings.market_data_bar_throttle_seconds

    return (
        dedent(
            f"""
            # Strategy service environment configuration
            # Generated from scripts/generate_strategy_env.py
            #
            # Copy this file to `.env.strategy`（或类似路径）后根据部署环境调整。
            # 服务会读取这些变量构建 FastAPI、Redis 推送与指标调度设置，
            # 并保留 IB 连接参数以便需要时复用。
            # 参阅 docs/ib_service_client_template.md 与 docs/ib_connection_manager.md
            # 获取 IB 连接的详细说明。

            # FastAPI metadata
            STRATEGY_APP_NAME="{service_settings.app_name}"
            STRATEGY_APP_VERSION="{service_settings.version}"
            STRATEGY_APP_DEBUG={str(service_settings.debug).lower()}
            STRATEGY_DOCS_URL="{service_settings.docs_url or '/docs'}"
            STRATEGY_REDOC_URL="{service_settings.redoc_url or '/docs'}"
            STRATEGY_OPENAPI_URL="{service_settings.openapi_url}"

            # Request correlation
            STRATEGY_REQUEST_ID_HEADER="{service_settings.request_id_header}"

            # CORS configuration
            STRATEGY_CORS_ENABLED={str(service_settings.cors_enabled).lower()}
            STRATEGY_CORS_ALLOW_ORIGINS={_serialise_cors(service_settings.cors_allow_origins)}
            STRATEGY_CORS_ALLOW_METHODS={_serialise_cors(service_settings.cors_allow_methods)}
            STRATEGY_CORS_ALLOW_HEADERS={_serialise_cors(service_settings.cors_allow_headers)}

            # Redis publish/subscribe channels
            STRATEGY_STATUS_CHANNEL="{service_settings.status_channel}"
            STRATEGY_METRICS_CHANNEL="{service_settings.metrics_channel}"
            STRATEGY_PUBLISH_STATUS_EVENTS={str(service_settings.publish_status_events).lower()}
            STRATEGY_PUBLISH_METRIC_EVENTS={str(service_settings.publish_metric_events).lower()}

            # Market data subscription channels (shared with market_data & risk services)
            MARKET_DATA_REDIS_CHANNEL_PREFIX="{market_channels['MARKET_DATA_REDIS_CHANNEL_PREFIX']}"
            MARKET_DATA_REDIS_DOM_CHANNEL="{market_channels['MARKET_DATA_REDIS_DOM_CHANNEL']}"
            MARKET_DATA_REDIS_TICKER_CHANNEL="{market_channels['MARKET_DATA_REDIS_TICKER_CHANNEL']}"
            MARKET_DATA_REDIS_BAR_CHANNEL="{market_channels['MARKET_DATA_REDIS_BAR_CHANNEL']}"

            # Metrics scheduling
            STRATEGY_METRICS_REFRESH_INTERVAL={service_settings.metrics_refresh_interval}
            STRATEGY_PERFORMANCE_PERIODS="{performance_periods}"

            # Strategy discovery
            STRATEGY_SOURCE_DIR="{service_settings.strategy_source_dir}"
            STRATEGY_PACKAGE="{service_settings.strategy_package}"

            # Market data REST integration
            STRATEGY_MARKET_DATA_BASE_URL="{market_data_base_url}"
            STRATEGY_MARKET_DATA_TIMEOUT={market_data_timeout}
            STRATEGY_MARKET_DATA_SYMBOLS="{market_data_symbols}"
            STRATEGY_MARKET_DATA_DOM_THROTTLE_SECONDS={dom_throttle}
            STRATEGY_MARKET_DATA_TICKER_THROTTLE_SECONDS={ticker_throttle}
            STRATEGY_MARKET_DATA_BAR_THROTTLE_SECONDS={bar_throttle}

            # Orders service REST integration
            STRATEGY_ORDERS_BASE_URL="{strategy_orders_base_url}"
            STRATEGY_ORDERS_TIMEOUT={strategy_orders_timeout}

            # Orders service publish/subscribe channels (shared with the Orders service)
            STRATEGY_ORDERS_CHANNEL_PREFIX="{strategy_orders_channel_prefix}"
            STRATEGY_ORDERS_STATUS_CHANNEL="{strategy_orders_status_channel}"
            STRATEGY_ORDERS_FILL_CHANNEL="{strategy_orders_fill_channel}"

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

            # IB Gateway connection (optional)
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


def generate_strategy_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/strategy_service.env"),
        help="Path to the environment file to generate (default: config/strategy_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_strategy_env(args.output, overwrite=args.overwrite)
    print(f"Generated strategy service environment file at: {path}")


if __name__ == "__main__":
    main()
