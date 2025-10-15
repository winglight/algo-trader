#!/usr/bin/env python3
"""Generate an environment file for the Orders service configuration."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from textwrap import dedent


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import load_shared_env_values
from src.ib.config import IBGatewaySettings
from src.orders.config import OrdersServiceSettings


def _default_content() -> str:
    orders_settings = OrdersServiceSettings()

    shared_env = load_shared_env_values()
    shared_env_with_quotes = load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )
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

    return (
        dedent(
            f"""
            # Orders service environment configuration
            # Generated from scripts/generate_orders_env.py
            #
            # Copy this file to `.env.orders` (或类似路径) 并根据部署环境调整变量。
            # 服务在启动时会读取这些变量。详见 docs/ib_service_client_template.md
            # 与 docs/ib_connection_manager.md 获取更多配置说明。

            # FastAPI metadata
            ORDERS_APP_NAME="{orders_settings.app_name}"
            ORDERS_APP_VERSION="{orders_settings.version}"
            ORDERS_APP_DEBUG={str(orders_settings.debug).lower()}
            ORDERS_DOCS_URL="{orders_settings.docs_url or '/docs'}"
            ORDERS_REDOC_URL="{orders_settings.redoc_url or '/docs'}"
            ORDERS_OPENAPI_URL="{orders_settings.openapi_url}"

            # Request correlation
            ORDERS_REQUEST_ID_HEADER="{orders_settings.request_id_header}"

            # Redis publish/subscribe channels
            ORDERS_REDIS_CHANNEL_PREFIX="{orders_settings.redis_channel_prefix}"
            ORDERS_REDIS_STATUS_CHANNEL="{orders_settings.redis_status_channel}"
            ORDERS_REDIS_FILL_CHANNEL="{orders_settings.redis_fill_channel}"

            # Default order parameters
            ORDERS_DEFAULT_STOCK_EXCHANGE="{orders_settings.default_stock_exchange}"
            ORDERS_DEFAULT_STOCK_CURRENCY="{orders_settings.default_stock_currency}"
            ORDERS_DEFAULT_FUTURE_EXCHANGE="{orders_settings.default_future_exchange}"
            ORDERS_DEFAULT_FUTURE_CURRENCY="{orders_settings.default_future_currency}"
            ORDERS_DEFAULT_TIF="{orders_settings.default_time_in_force}"

            # Event publishing
            ORDERS_ENABLE_STATUS_EVENTS={str(orders_settings.enable_status_events).lower()}
            ORDERS_ENABLE_FILL_EVENTS={str(orders_settings.enable_fill_events).lower()}

            # Service discovery registration
            ORDERS_SERVICE_REGISTRY_ENABLED={str(orders_settings.service_registry_enabled).lower()}
            ORDERS_SERVICE_REGISTRY_NAME="{orders_settings.service_registry_name}"
            ORDERS_SERVICE_REGISTRY_SCHEME="{orders_settings.service_registry_scheme}"
            ORDERS_SERVICE_REGISTRY_HOST="{orders_settings.service_registry_host}"
            ORDERS_SERVICE_REGISTRY_PORT={orders_settings.service_registry_port}
            ORDERS_SERVICE_REGISTRY_URL="{orders_settings.service_registry_url or ''}"
            ORDERS_SERVICE_REGISTRY_KEY="{orders_settings.service_registry_key}"
            ORDERS_SERVICE_REGISTRY_HEARTBEAT={orders_settings.service_registry_heartbeat}

            # Automatic IB client setup (1 to enable, 0 to disable)
            ORDERS_AUTO_CONFIGURE_IB=1

            # Logging configuration
            LOG_DIR={log_dir}
            LOG_LEVEL={log_level}
            LOG_STREAM={log_stream}

            # Shared directories
            DATA_DIR=data

            # Redis connection URL
            REDIS_URL={shared_env["REDIS_URL"]}

            # MariaDB connection (inherits values from the root `.env`)
            MARIADB_URL={shared_env_with_quotes["MARIADB_URL"]}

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


def generate_orders_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/orders_service.env"),
        help="Path to the environment file to generate (default: config/orders_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_orders_env(args.output, overwrite=args.overwrite)
    print(f"Generated orders service environment file at: {path}")


if __name__ == "__main__":
    main()
