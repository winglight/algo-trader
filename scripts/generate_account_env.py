#!/usr/bin/env python3
"""Generate an environment file for the Account service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from textwrap import dedent


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.account.config import AccountServiceSettings
from src.account.environment import (
    ACCOUNT_ENV_PRIMARY_PATHS,
    ensure_account_env_loaded,
)
from src.ib.config import IBGatewaySettings


def _default_content() -> str:
    ensure_account_env_loaded()

    account_settings = AccountServiceSettings()
    ib_settings = IBGatewaySettings.from_env()

    env = os.environ

    def _env_value(key: str, default: str = "") -> str:
        value = env.get(key)
        if value is None or value == "":
            return default
        return value

    redis_url = _env_value("REDIS_URL", "redis://127.0.0.1:6379/0")
    mariadb_url = _env_value("MARIADB_URL", "")
    mariadb_pool_size = _env_value("MARIADB_POOL_SIZE", "")
    mariadb_max_overflow = _env_value("MARIADB_MAX_OVERFLOW", "")
    mariadb_pool_recycle = _env_value("MARIADB_POOL_RECYCLE", "")
    mariadb_retry_attempts = _env_value("MARIADB_RETRY_ATTEMPTS", "")
    mariadb_retry_base_delay = _env_value("MARIADB_RETRY_BASE_DELAY", "")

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
        ACCOUNT_REDOC_URL="{account_settings.redoc_url or '/redoc'}"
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

        # Automatic IB client setup (1 to enable, 0 to disable)
        ACCOUNT_AUTO_CONFIGURE_IB=1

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
        help="Path to the environment file to generate (default: config/.env.account)",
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

