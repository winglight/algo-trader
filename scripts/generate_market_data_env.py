#!/usr/bin/env python3
"""Generate an environment file for the Market Data service configuration."""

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
from src.market_data.config import (
    load_market_data_api_settings,
    load_market_data_settings,
)

from scripts.pubsub_channels import (
    MARKET_CHANNEL_ENV_VARS,
    resolve_market_data_channels,
)


def _serialise_cors(values: tuple[str, ...]) -> str:
    if not values:
        return "*"
    return ",".join(values)


def _default_content() -> str:
    env = dict(os.environ)
    shared_market_env = load_shared_env_values(
        (*MARKET_CHANNEL_ENV_VARS, "MARKET_DATA_PATH"), prefer_env=False
    )
    for key, value in shared_market_env.items():
        if value and key not in env:
            env[key] = value

    api_settings = load_market_data_api_settings(env)
    market_channels = resolve_market_data_channels(env)
    env.update(market_channels)
    service_settings = load_market_data_settings(env)

    shared_env = load_shared_env_values()
    redis_url = shared_env["REDIS_URL"]
    log_dir = shared_env.get("LOG_DIR", "logs")
    log_level = shared_env.get("LOG_LEVEL", "WARNING") or "WARNING"
    log_stream = shared_env.get("LOG_STREAM", "1") or "1"

    base_ib = IBGatewaySettings()
    ib_host = shared_env["IB_GATEWAY_HOST"] or base_ib.host
    try:
        ib_port = int(shared_env["IB_GATEWAY_PORT"])
    except (TypeError, ValueError):
        ib_port = base_ib.port
    ib_settings = IBGatewaySettings(host=ib_host, port=ib_port)
    market_data_path = env.get("MARKET_DATA_PATH", "data/market-data")

    return (
        dedent(
            f"""
            # Market Data service environment configuration
            # Generated from scripts/generate_market_data_env.py
            #
            # Copy this file to `.env.market_data` (或类似路径) 并根据部署环境调整变量。
            # 服务会读取这些变量构建 FastAPI 应用、行情订阅参数与 IB 客户端。
            # 参阅 docs/ib_service_client_template.md 与 docs/ib_connection_manager.md
            # 获取 IB 连接的详细说明。

            # FastAPI metadata
            MARKET_DATA_APP_NAME="{api_settings.app_name}"
            MARKET_DATA_APP_VERSION="{api_settings.version}"
            MARKET_DATA_APP_DEBUG={str(api_settings.debug).lower()}
            MARKET_DATA_DOCS_URL="{api_settings.docs_url or '/docs'}"
            MARKET_DATA_REDOC_URL="{api_settings.redoc_url or '/docs'}"
            MARKET_DATA_OPENAPI_URL="{api_settings.openapi_url}"
            MARKET_DATA_REQUEST_ID_HEADER="{api_settings.request_id_header}"
            MARKET_DATA_DEFAULT_TIMEFRAME="{api_settings.default_timeframe}"

            # CORS configuration
            MARKET_DATA_CORS_ENABLED={str(api_settings.cors_enabled).lower()}
            MARKET_DATA_CORS_ALLOW_ORIGINS={_serialise_cors(api_settings.cors_allow_origins)}
            MARKET_DATA_CORS_ALLOW_METHODS={_serialise_cors(api_settings.cors_allow_methods)}
            MARKET_DATA_CORS_ALLOW_HEADERS={_serialise_cors(api_settings.cors_allow_headers)}

            # Redis publish/subscribe channels
            MARKET_DATA_REDIS_CHANNEL_PREFIX="{market_channels['MARKET_DATA_REDIS_CHANNEL_PREFIX']}"
            MARKET_DATA_REDIS_DOM_CHANNEL="{market_channels['MARKET_DATA_REDIS_DOM_CHANNEL']}"
            MARKET_DATA_REDIS_TICKER_CHANNEL="{market_channels['MARKET_DATA_REDIS_TICKER_CHANNEL']}"
            MARKET_DATA_REDIS_BAR_CHANNEL="{market_channels['MARKET_DATA_REDIS_BAR_CHANNEL']}"

            # Subscription defaults
            MARKET_DATA_DEFAULT_DEPTH_ROWS={service_settings.default_depth_rows}
            MARKET_DATA_DOM_THROTTLE_SECONDS={service_settings.dom_throttle_seconds}
            MARKET_DATA_PRICE_THROTTLE_SECONDS={service_settings.price_throttle_seconds}
            MARKET_DATA_BAR_THROTTLE_SECONDS={service_settings.bar_throttle_seconds}
            MARKET_DATA_AUTO_RESTART={str(service_settings.auto_restart).lower()}
            MARKET_DATA_RESTART_DELAY_SECONDS={service_settings.restart_delay_seconds}
            MARKET_DATA_DEFAULT_BAR_SIZE="{service_settings.default_bar_size}"
            MARKET_DATA_DEFAULT_BAR_DURATION="{service_settings.default_bar_duration}"
            MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW="{service_settings.default_bar_what_to_show}"
            MARKET_DATA_DEFAULT_BAR_USE_RTH={str(service_settings.default_bar_use_rth).lower()}
            MARKET_DATA_DEFAULT_STOCK_EXCHANGE="{service_settings.default_stock_exchange}"
            MARKET_DATA_DEFAULT_STOCK_CURRENCY="{service_settings.default_stock_currency}"
            MARKET_DATA_DEFAULT_FOREX_EXCHANGE="{service_settings.default_forex_exchange}"
            MARKET_DATA_DEFAULT_FOREX_CURRENCY="{service_settings.default_forex_currency}"
            MARKET_DATA_DEFAULT_FUTURE_EXCHANGE="{service_settings.default_future_exchange}"
            MARKET_DATA_DEFAULT_FUTURE_CURRENCY="{service_settings.default_future_currency}"
            MARKET_DATA_DEFAULT_INDEX_EXCHANGE="{service_settings.default_index_exchange}"
            MARKET_DATA_DEFAULT_INDEX_CURRENCY="{service_settings.default_index_currency}"

            # Local persistence configuration
            MARKET_DATA_PERSISTENCE_ENABLED={str(service_settings.persistence.enabled).lower()}
            MARKET_DATA_PERSISTENCE_BASE_PATH="{service_settings.persistence.base_path}"
            MARKET_DATA_PERSISTENCE_BARS_SUBDIR="{service_settings.persistence.bars_subdirectory or ''}"
            MARKET_DATA_PERSISTENCE_DOM_SUBDIR="{service_settings.persistence.dom_subdirectory}"
            MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS={service_settings.persistence.flush_interval_seconds}
            MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE={service_settings.persistence.max_batch_size}
            MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE={service_settings.persistence.max_queue_size}

            # Service discovery registration
            MARKET_DATA_SERVICE_REGISTRY_ENABLED={str(api_settings.service_registry_enabled).lower()}
            MARKET_DATA_SERVICE_REGISTRY_NAME="{api_settings.service_registry_name}"
            MARKET_DATA_SERVICE_REGISTRY_SCHEME="{api_settings.service_registry_scheme}"
            MARKET_DATA_SERVICE_REGISTRY_HOST="{api_settings.service_registry_host}"
            MARKET_DATA_SERVICE_REGISTRY_PORT={api_settings.service_registry_port}
            MARKET_DATA_SERVICE_REGISTRY_URL="{api_settings.service_registry_url or ''}"
            MARKET_DATA_SERVICE_REGISTRY_KEY="{api_settings.service_registry_key}"
            MARKET_DATA_SERVICE_REGISTRY_HEARTBEAT={api_settings.service_registry_heartbeat}

            # Logging configuration
            LOG_DIR={log_dir}
            LOG_LEVEL={log_level}
            LOG_STREAM={log_stream}

            # Shared storage/configuration
            DATA_DIR=data
            REDIS_URL={redis_url}
            MARKET_DATA_PATH={market_data_path}

            # IB Gateway connection (see docs/ib_connection_manager.md for details)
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


def generate_market_data_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/market_data_service.env"),
        help="Path to the environment file to generate (default: config/market_data_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_market_data_env(args.output, overwrite=args.overwrite)
    print(f"Generated market data service environment file at: {path}")


if __name__ == "__main__":
    main()

