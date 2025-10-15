#!/usr/bin/env python3
"""Generate an environment file for the Account service configuration."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from textwrap import dedent


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import load_shared_env_values
from src.account.config import AccountServiceSettings
from src.account.environment import (
    ACCOUNT_ENV_PRIMARY_PATHS,
    ensure_account_env_loaded,
)
from src.ib.config import IBGatewaySettings


def _default_content() -> str:
    ensure_account_env_loaded()

    account_settings = AccountServiceSettings()
    shared_env = load_shared_env_values()
    shared_env_with_quotes = load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )
    redis_url = shared_env["REDIS_URL"]
    mariadb_url = shared_env_with_quotes["MARIADB_URL"]
    mariadb_pool_size = shared_env.get("MARIADB_POOL_SIZE", "10") or "10"
    mariadb_max_overflow = shared_env.get("MARIADB_MAX_OVERFLOW", "5") or "5"
    mariadb_pool_recycle = shared_env.get("MARIADB_POOL_RECYCLE", "1800") or "1800"
    mariadb_retry_attempts = shared_env.get("MARIADB_RETRY_ATTEMPTS", "3") or "3"
    mariadb_retry_base_delay = shared_env.get("MARIADB_RETRY_BASE_DELAY", "0.2") or "0.2"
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

    return dedent(
        f"""
        # Account service environment configuration
        # Generated from scripts/generate_account_env.py
        #
        # This file mirrors the shared connectivity values from the root `.env` so
        # that Account service instances stay in sync with the main application.
        # See docs/ib_service_client_template.md and docs/ib_connection_manager.md
        # for detailed guidance.

        # FastAPI metadata
        ACCOUNT_APP_NAME="{account_settings.app_name}"
        ACCOUNT_APP_VERSION="{account_settings.version}"
        ACCOUNT_APP_DEBUG={str(account_settings.debug).lower()}
        ACCOUNT_DOCS_URL="{account_settings.docs_url or '/docs'}"
        ACCOUNT_REDOC_URL="{account_settings.redoc_url or '/docs'}"
        ACCOUNT_OPENAPI_URL="{account_settings.openapi_url}"

        # CORS configuration
        ACCOUNT_CORS_ENABLED={str(account_settings.cors_enabled).lower()}
        ACCOUNT_CORS_ALLOW_ORIGINS=*
        ACCOUNT_CORS_ALLOW_METHODS=*
        ACCOUNT_CORS_ALLOW_HEADERS=*

        # Redis publish/subscribe channels
        ACCOUNT_REDIS_CHANNEL_PREFIX=""
        ACCOUNT_REDIS_ACCOUNT_CHANNEL="{account_settings.redis_account_channel}"
        ACCOUNT_REDIS_POSITIONS_CHANNEL="{account_settings.redis_positions_channel}"

        # Account data publishing
        ACCOUNT_PUBLISH_ON_STARTUP={str(account_settings.publish_on_startup).lower()}
        ACCOUNT_SUBSCRIPTION_POLL_INTERVAL={account_settings.subscription_poll_interval}
        ACCOUNT_SUBSCRIPTION_QUEUE=""

        # Request correlation
        ACCOUNT_REQUEST_ID_HEADER="{account_settings.request_id_header}"

        # Service discovery registration
        ACCOUNT_SERVICE_REGISTRY_ENABLED={str(account_settings.service_registry_enabled).lower()}
        ACCOUNT_SERVICE_REGISTRY_NAME="{account_settings.service_registry_name}"
        ACCOUNT_SERVICE_REGISTRY_SCHEME="{account_settings.service_registry_scheme}"
        ACCOUNT_SERVICE_REGISTRY_HOST="{account_settings.service_registry_host}"
        ACCOUNT_SERVICE_REGISTRY_PORT={account_settings.service_registry_port}
        ACCOUNT_SERVICE_REGISTRY_URL="{account_settings.service_registry_url or ''}"
        ACCOUNT_SERVICE_REGISTRY_KEY="{account_settings.service_registry_key}"
        ACCOUNT_SERVICE_REGISTRY_HEARTBEAT={account_settings.service_registry_heartbeat}

        # Automatic IB client setup (1 to enable, 0 to disable)
        ACCOUNT_AUTO_CONFIGURE_IB=1

        # Logging configuration
        LOG_DIR={log_dir}
        LOG_LEVEL={log_level}
        LOG_STREAM={log_stream}

        # Shared directories
        DATA_DIR=data

        # Redis connection URL
        REDIS_URL={redis_url}

        # MariaDB connection (inherits values from the root `.env`)
        MARIADB_URL={mariadb_url}
        MARIADB_POOL_SIZE={mariadb_pool_size}
        MARIADB_MAX_OVERFLOW={mariadb_max_overflow}
        MARIADB_POOL_RECYCLE={mariadb_pool_recycle}
        MARIADB_RETRY_ATTEMPTS={mariadb_retry_attempts}
        MARIADB_RETRY_BASE_DELAY={mariadb_retry_base_delay}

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
    ).strip() + "\n"


def generate_account_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=ACCOUNT_ENV_PRIMARY_PATHS[0],
        help="Path to the environment file to generate (default: config/account_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_account_env(args.output, overwrite=args.overwrite)
    print(f"Generated account service environment file at: {path}")


if __name__ == "__main__":
    main()

