#!/usr/bin/env python3
"""Generate an environment file for the Broker Runner service."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlparse


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.broker_runner.settings import BrokerRunnerSettings  # noqa: E402


TEMPLATE_PATH = ROOT_DIR / "config" / "broker_runner_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)
    base_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    env = dict(base_env)

    settings = BrokerRunnerSettings.from_env(env)
    computed = {
        "BROKER_RUNNER_APP_NAME": settings.app_name,
        "BROKER_RUNNER_APP_VERSION": settings.version,
        "BROKER_RUNNER_APP_DEBUG": settings.debug,
        "BROKER_RUNNER_DOCS_URL": settings.docs_url or "",
        "BROKER_RUNNER_REDOC_URL": settings.redoc_url or "",
        "BROKER_RUNNER_OPENAPI_URL": settings.openapi_url or "",
        "BROKER_RUNNER_HOST": settings.host,
        "BROKER_RUNNER_PORT": settings.port,
        "BROKER_RUNNER_ADAPTER_ENTRYPOINT": settings.adapter_entrypoint,
        "BROKER_RUNNER_EVENT_CHANNEL_PREFIX": settings.event_channel_prefix,
        "BROKER_RUNNER_REQUEST_TIMEOUT_SECONDS": settings.request_timeout_seconds,
        "BROKER_RUNNER_STREAM_QUEUE_SIZE": settings.stream_queue_size,
        "BROKER_RUNNER_SERVICE_REGISTRY_ENABLED": settings.service_registry_enabled,
        "BROKER_RUNNER_SERVICE_REGISTRY_NAME": settings.service_registry_name,
        "BROKER_RUNNER_SERVICE_REGISTRY_SCHEME": settings.service_registry_scheme,
        "BROKER_RUNNER_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry_host,
            "broker-runner-service",
        ),
        "BROKER_RUNNER_SERVICE_REGISTRY_PORT": settings.service_registry_port,
        "BROKER_RUNNER_SERVICE_REGISTRY_URL": settings.service_registry_url or "",
        "BROKER_RUNNER_SERVICE_REGISTRY_KEY": settings.service_registry_key,
        "BROKER_RUNNER_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry_heartbeat,
        "BROKER_RUNNER_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry_registration_attempts,
        "BROKER_RUNNER_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry_restart_mode or "",
        "BROKER_RUNNER_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry_docker_container or "",
        "BROKER_RUNNER_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry_docker_host or "",
    }
    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)

    shared = load_shared_env_values(
        (
            "LOG_DIR",
            "LOG_LEVEL",
            "LOG_STREAM",
            "REDIS_URL",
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
    apply_overrides(config, shared)
    apply_root_env_overrides(config)

    if "IB_GATEWAY_HOST" in config:
        config["BROKER_RUNNER_IB_GATEWAY_HOST"] = str(config.pop("IB_GATEWAY_HOST"))
    if "IB_GATEWAY_PORT" in config:
        config["BROKER_RUNNER_IB_GATEWAY_PORT"] = str(config.pop("IB_GATEWAY_PORT"))
    if "IB_CLIENT_ID" in config:
        config["BROKER_RUNNER_IB_CLIENT_ID"] = str(config.pop("IB_CLIENT_ID"))
    if "IB_CONNECT_TIMEOUT" in config:
        config["BROKER_RUNNER_IB_CONNECT_TIMEOUT"] = str(config.pop("IB_CONNECT_TIMEOUT"))
    if "IB_READ_ONLY" in config:
        config["BROKER_RUNNER_IB_READ_ONLY"] = str(config.pop("IB_READ_ONLY"))
    if "IB_ACCOUNT" in config:
        config["BROKER_RUNNER_IB_ACCOUNT"] = str(config.pop("IB_ACCOUNT"))
    if "IB_MARKET_DATA_DEPTH_ROWS" in config:
        config["BROKER_RUNNER_IB_MARKET_DATA_DEPTH_ROWS"] = str(
            config.pop("IB_MARKET_DATA_DEPTH_ROWS")
        )
    if "IB_MARKET_DATA_QUEUE_SIZE" in config:
        config["BROKER_RUNNER_IB_MARKET_DATA_QUEUE_SIZE"] = str(
            config.pop("IB_MARKET_DATA_QUEUE_SIZE")
        )

    content = render_env_template(TEMPLATE_PATH, config)
    redis_url = base_env.get("REDIS_URL") or config.get("REDIS_URL")
    if redis_url:
        content = re.sub(
            r"^REDIS_URL=.*$",
            f"REDIS_URL={_container_redis_url(redis_url)}",
            content,
            flags=re.MULTILINE,
        )
    return content


def _container_redis_url(url: str) -> str:
    parsed = urlparse(url.strip().strip('"').strip("'"))
    auth = ""
    if parsed.username:
        auth = parsed.username
    if parsed.password:
        auth = f"{auth}:{parsed.password}" if auth else f":{parsed.password}"
    netloc = f"{auth}@redis:6379" if auth else "redis:6379"
    return f"redis://{netloc}{parsed.path or '/0'}"


def generate_broker_runner_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_default_content(), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/broker_runner_service.env"),
        help="Path to the environment file to generate (default: config/broker_runner_service.env)",
    )
    parser.add_argument("--overwrite", action="store_true", help="Overwrite the output file if it exists.")
    args = parser.parse_args()
    path = generate_broker_runner_env(args.output, overwrite=args.overwrite)
    print(f"Generated broker runner service environment file at: {path}")


if __name__ == "__main__":
    main()
