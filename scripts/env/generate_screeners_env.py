#!/usr/bin/env python3
"""Generate the local Screeners service environment file."""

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
    render_env_template,
    resolve_service_registry_host,
)
from src.screeners.settings import load_screeners_settings  # noqa: E402


TEMPLATE_PATH = ROOT_DIR / "config" / "screeners_service.env.example"


def _container_url(raw: str, *, host: str, default_port: int) -> str:
    parsed = urlparse(raw.strip('"').strip("'"))
    if not parsed.scheme:
        return raw
    auth = ""
    if parsed.username:
        auth = parsed.username
    if parsed.password:
        auth = f"{auth}:{parsed.password}" if auth else f":{parsed.password}"
    netloc = f"{auth}@{host}:{parsed.port or default_port}" if auth else f"{host}:{parsed.port or default_port}"
    return parsed._replace(netloc=netloc).geturl()


def _default_content() -> str:
    settings = load_screeners_settings()
    config = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    computed = {
        "SCREENERS_APP_NAME": settings.app_name,
        "SCREENERS_APP_VERSION": settings.version,
        "SCREENERS_APP_DEBUG": settings.debug,
        "SCREENERS_DOCS_URL": settings.docs_url or "",
        "SCREENERS_REDOC_URL": settings.redoc_url or "",
        "SCREENERS_OPENAPI_URL": settings.openapi_url,
        "SCREENERS_REQUEST_ID_HEADER": settings.request_id_header,
        "SCREENERS_HOST": settings.host,
        "SCREENERS_PORT": settings.port,
        "SCREENERS_DATABASE_REQUIRED": settings.database_required,
        "SCREENERS_REDIS_REQUIRED": settings.redis_required,
        "SCREENERS_SERVICE_REGISTRY_ENABLED": settings.service_registry_enabled,
        "SCREENERS_SERVICE_REGISTRY_NAME": settings.service_registry_name,
        "SCREENERS_SERVICE_REGISTRY_SCHEME": settings.service_registry_scheme,
        "SCREENERS_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry_host, "algo-trader-screeners"
        ),
        "SCREENERS_SERVICE_REGISTRY_PORT": settings.service_registry_port,
        "SCREENERS_SERVICE_REGISTRY_URL": settings.service_registry_url or "",
        "SCREENERS_SERVICE_REGISTRY_KEY": settings.service_registry_key,
        "SCREENERS_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry_heartbeat,
        "SCREENERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": (
            settings.service_registry_registration_attempts
        ),
        "SCREENERS_SERVICE_REGISTRY_RESTART_MODE": (
            settings.service_registry_restart_mode or ""
        ),
        "SCREENERS_SERVICE_REGISTRY_DOCKER_CONTAINER": (
            settings.service_registry_docker_container or ""
        ),
        "SCREENERS_SERVICE_REGISTRY_DOCKER_HOST": (
            settings.service_registry_docker_host or ""
        ),
        "SCREENERS_SERVICE_DISCOVERY_ENABLED": settings.service_discovery_enabled,
        "SCREENERS_BROKER_RUNNER_SERVICE_NAME": settings.broker_runner_service_name,
        "SCREENERS_BROKER_RUNNER_SERVICE_URL": settings.broker_runner_service_url or "",
        "SCREENERS_MARKET_DATA_SERVICE_NAME": settings.market_data_service_name,
        "SCREENERS_MARKET_DATA_SERVICE_URL": settings.market_data_service_url or "",
        "SCREENERS_STRATEGY_SPEC_SERVICE_NAME": settings.strategy_spec_service_name,
        "SCREENERS_STRATEGY_SPEC_SERVICE_URL": settings.strategy_spec_service_url or "",
        "SCREENERS_DEPENDENCY_TIMEOUT_SECONDS": settings.dependency_timeout_seconds,
        "SCREENERS_RETENTION_DAYS": settings.retention_days,
        "SCREENERS_RETENTION_CLEANUP_INTERVAL_SECONDS": (
            settings.retention_cleanup_interval_seconds
        ),
        "SCREENERS_RETENTION_CLEANUP_ENABLED": settings.retention_cleanup_enabled,
        "SCREENERS_CATALOG_SYNC_ENABLED": settings.catalog_sync_enabled,
        "SCREENERS_CATALOG_SYNC_TIMEZONE": settings.catalog_sync_timezone,
        "SCREENERS_CATALOG_SYNC_HOUR": settings.catalog_sync_hour,
        "SCREENERS_CATALOG_SYNC_MINUTE": settings.catalog_sync_minute,
        "SCREENERS_CATALOG_LOCK_KEY": settings.catalog_lock_key,
        "SCREENERS_CATALOG_LOCK_TTL_SECONDS": settings.catalog_lock_ttl_seconds,
        "SCREENERS_CATALOG_MAX_XML_BYTES": settings.catalog_max_xml_bytes,
        "SCREENERS_CATALOG_MIN_COUNT_RATIO": settings.catalog_min_count_ratio,
        "SCREENERS_CATALOG_STALE_AFTER_HOURS": settings.catalog_stale_after_hours,
    }
    for key, value in computed.items():
        config[key] = str(value).lower() if isinstance(value, bool) else str(value)
    shared = load_shared_env_values(
        ("LOG_DIR", "LOG_LEVEL", "LOG_STREAM", "LOG_RETENTION_DAYS", "REDIS_URL", "MARIADB_URL"),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared)
    apply_root_env_overrides(config)
    content = render_env_template(TEMPLATE_PATH, config)
    root_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    redis_url = root_env.get("REDIS_URL") or config.get("REDIS_URL")
    mariadb_url = root_env.get("MARIADB_URL") or config.get("MARIADB_URL")
    if redis_url:
        normalized = _container_url(redis_url, host="redis", default_port=6379)
        content = re.sub(r"^REDIS_URL=.*$", f"REDIS_URL={normalized}", content, flags=re.MULTILINE)
    if mariadb_url:
        normalized = _container_url(mariadb_url, host="mariadb", default_port=3306)
        content = re.sub(
            r"^MARIADB_URL=.*$", f"MARIADB_URL={normalized}", content, flags=re.MULTILINE
        )
    return content


def generate_screeners_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(f"Refusing to overwrite existing file: {path}. Use --overwrite.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_default_content(), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/screeners_service.env"),
    )
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    generated = generate_screeners_env(args.output, overwrite=args.overwrite)
    print(f"Generated Screeners service environment file at: {generated}")


if __name__ == "__main__":
    main()
