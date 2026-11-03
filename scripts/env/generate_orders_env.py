#!/usr/bin/env python3
"""Generate an environment file for the Orders service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    normalize_mariadb_url,
    normalize_redis_url,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.orders.config import OrdersServiceSettings, load_orders_settings


TEMPLATE_PATH = ROOT_DIR / "config/orders_service.env.example"


def _default_content() -> str:
    orders_settings_env = _orders_settings_env()
    orders_settings = (
        load_orders_settings(orders_settings_env)
        if orders_settings_env
        else OrdersServiceSettings()
    )
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)

    computed_values = {
        "ORDERS_APP_NAME": orders_settings.app_name,
        "ORDERS_APP_VERSION": orders_settings.version,
        "ORDERS_APP_DEBUG": orders_settings.debug,
        "ORDERS_DOCS_URL": orders_settings.docs_url or "/docs",
        "ORDERS_REDOC_URL": orders_settings.redoc_url or "/docs",
        "ORDERS_OPENAPI_URL": orders_settings.openapi_url,
        "ORDERS_REQUEST_ID_HEADER": orders_settings.request_id_header,
        "ORDERS_REDIS_CHANNEL_PREFIX": orders_settings.redis_channel_prefix,
        "ORDERS_REDIS_STATUS_CHANNEL": orders_settings.redis_status_channel,
        "ORDERS_REDIS_FILL_CHANNEL": orders_settings.redis_fill_channel,
        "ORDERS_REDIS_SYNC_CHANNEL": orders_settings.redis_sync_channel,
        "ORDERS_DEFAULT_STOCK_EXCHANGE": orders_settings.default_stock_exchange,
        "ORDERS_DEFAULT_STOCK_CURRENCY": orders_settings.default_stock_currency,
        "ORDERS_DEFAULT_FUTURE_EXCHANGE": orders_settings.default_future_exchange,
        "ORDERS_DEFAULT_FUTURE_CURRENCY": orders_settings.default_future_currency,
        "ORDERS_DEFAULT_TIF": orders_settings.default_time_in_force,
        "ORDERS_ENABLE_STATUS_EVENTS": orders_settings.enable_status_events,
        "ORDERS_ENABLE_FILL_EVENTS": orders_settings.enable_fill_events,
        "ORDERS_SERVICE_REGISTRY_ENABLED": orders_settings.service_registry_enabled,
        "ORDERS_SERVICE_REGISTRY_NAME": orders_settings.service_registry_name,
        "ORDERS_SERVICE_REGISTRY_SCHEME": orders_settings.service_registry_scheme,
        "ORDERS_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            orders_settings.service_registry_host,
            "orders-service",
        ),
        "ORDERS_SERVICE_REGISTRY_PORT": orders_settings.service_registry_port,
        "ORDERS_SERVICE_REGISTRY_URL": orders_settings.service_registry_url or "",
        "ORDERS_SERVICE_REGISTRY_KEY": orders_settings.service_registry_key,
        "ORDERS_SERVICE_REGISTRY_HEARTBEAT": orders_settings.service_registry_heartbeat,
        "ORDERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": orders_settings.service_registry_registration_attempts,
        "ORDERS_SERVICE_REGISTRY_RESTART_MODE": orders_settings.service_registry_restart_mode or "",
        "ORDERS_SERVICE_REGISTRY_DOCKER_CONTAINER": orders_settings.service_registry_docker_container or "",
        "ORDERS_SERVICE_REGISTRY_DOCKER_HOST": orders_settings.service_registry_docker_host or "",
        "ORDERS_AUTO_CONFIGURE_BROKER_RUNNER": 1,
        "ORDERS_BROKER_RUNNER_URL": os.environ.get(
            "ORDERS_BROKER_RUNNER_URL",
            os.environ.get("BROKER_RUNNER_URL", "http://broker-runner-service:8115"),
        ),
        "ORDERS_SYNC_TIMEOUT_SECONDS": orders_settings.sync_timeout_seconds,
    }

    for key, value in computed_values.items():
        set_value_from_template(config, template_values, key, value)

    shared_env = load_shared_env_values(
        (
            "LOG_DIR",
            "LOG_LEVEL",
            "LOG_STREAM",
            "REDIS_URL",
            "MARIADB_URL",
            "BROKER_RUNNER_EVENT_CHANNEL_PREFIX",
        ),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)

    apply_root_env_overrides(config)

    # Root connection values are serialized dotenv scalars. Normalize their
    # decoded values, retaining this generator's root-before-process contract.
    base_env = load_env_file(ROOT_DIR / ".env", keep_quotes=False)
    for key, normalise in (
        ("REDIS_URL", normalize_redis_url),
        ("MARIADB_URL", normalize_mariadb_url),
    ):
        source = base_env.get(key) or config.get(key)
        if source:
            set_value_from_template(config, template_values, key, normalise(source))
    return render_env_template(TEMPLATE_PATH, config)


def _orders_settings_env() -> dict[str, str]:
    root_env_values = load_env_file(ROOT_DIR / ".env")
    resolved: dict[str, str] = dict(root_env_values)

    for key, value in os.environ.items():
        if value is None or value == "":
            continue
        resolved[key] = value

    return resolved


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
