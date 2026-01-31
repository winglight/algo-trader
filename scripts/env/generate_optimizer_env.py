#!/usr/bin/env python3
"""Generate an environment file for the Optimizer service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import re
from urllib.parse import urlparse
from scripts.env._env_shared import (
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
)


def _ensure_root_env_loaded() -> None:
    """Populate ``os.environ`` with values from the root ``.env`` when missing."""

    # ``load_optimizer_service_settings`` imports the Optimizer service package which
    # initialises parts of the application at import time. Those modules expect
    # certain configuration keys such as ``MARIADB_URL`` to be available in the
    # process environment. When this script runs via ``generate_all_envs.sh`` the
    # parent process typically hasn't loaded ``.env`` yet, so the application logs
    # noisy warnings about missing database URLs. We pre-fill the environment with
    # the relevant values from ``.env`` to avoid the false alarm.
    required_keys = ("MARIADB_URL",)
    root_values = load_shared_env_values(required_keys, prefer_env=False)

    for key, value in root_values.items():
        if key not in os.environ and value:
            os.environ[key] = value


_ensure_root_env_loaded()

from src.optimizer_service.config import (
    load_optimizer_example_defaults,
    load_optimizer_service_settings,
)


TEMPLATE_PATH = ROOT_DIR / "config/optimizer_service.env.example"


def _serialise(values: tuple[str, ...]) -> str:
    if not values:
        return "*"
    return ",".join(values)


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    template_defaults = load_env_file(TEMPLATE_PATH, keep_quotes=False)
    config: dict[str, str] = dict(template_values)

    env = dict(os.environ)
    project_env = load_env_file(ROOT_DIR / ".env", keep_quotes=False)
    base_defaults: dict[str, str] = {}
    base_defaults.update(load_optimizer_example_defaults())
    base_defaults.update(template_defaults)
    base_defaults.update(project_env)
    for key, value in base_defaults.items():
        if key not in env and value is not None and value != "":
            env[key] = value

    service_settings = load_optimizer_service_settings(env)

    queue_settings = service_settings.queue_settings
    retry_policy = queue_settings.retry_policy
    visibility_timeout = queue_settings.visibility_timeout.total_seconds()

    computed_values = {
        "OPTIMIZER_APP_NAME": service_settings.app_name,
        "OPTIMIZER_APP_VERSION": service_settings.version,
        "OPTIMIZER_APP_DEBUG": service_settings.debug,
        "OPTIMIZER_DOCS_URL": service_settings.docs_url or "/docs",
        "OPTIMIZER_REDOC_URL": service_settings.redoc_url or "/docs",
        "OPTIMIZER_OPENAPI_URL": service_settings.openapi_url,
        "OPTIMIZER_REQUEST_ID_HEADER": service_settings.request_id_header,
        "OPTIMIZER_CORS_ENABLED": service_settings.cors_enabled,
        "OPTIMIZER_CORS_ALLOW_ORIGINS": _serialise(
            service_settings.cors_allow_origins
        ),
        "OPTIMIZER_CORS_ALLOW_METHODS": _serialise(
            service_settings.cors_allow_methods
        ),
        "OPTIMIZER_CORS_ALLOW_HEADERS": _serialise(
            service_settings.cors_allow_headers
        ),
        "OPTIMIZER_PROGRESS_CHANNEL": service_settings.progress_channel,
        "OPTIMIZER_RESULT_CHANNEL": service_settings.result_channel,
        "OPTIMIZER_PUBLISH_PROGRESS": service_settings.publish_progress,
        "OPTIMIZER_PUBLISH_RESULTS": service_settings.publish_results,
        "OPTIMIZER_QUEUE_NAME": queue_settings.name,
        "OPTIMIZER_QUEUE_MAX_SIZE": queue_settings.max_size,
        "OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT": visibility_timeout,
        "OPTIMIZER_QUEUE_MAX_ATTEMPTS": retry_policy.max_attempts,
        "OPTIMIZER_QUEUE_BASE_DELAY": retry_policy.base_delay,
        "OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER": retry_policy.multiplier,
        "OPTIMIZER_QUEUE_MAX_DELAY": retry_policy.max_delay,
        "OPTIMIZER_STRATEGY_OUTPUT_DIR": service_settings.strategy_output_dir,
        "OPTIMIZER_STRATEGY_PACKAGE": service_settings.strategy_package,
        "OPTIMIZER_WORKER_CONCURRENCY": service_settings.worker_concurrency,
        "OPTIMIZER_WORKER_POLL_INTERVAL": service_settings.worker_poll_interval,
        "OPTIMIZER_UI_ENABLED": service_settings.ui_enabled,
        "OPTIMIZER_UI_INDEX_PATH": service_settings.ui_index_path,
        "OPTIMIZER_UI_COMPARE_PATH": service_settings.ui_compare_path,
        "OPTIMIZER_UI_STATIC_MOUNT": service_settings.ui_static_mount,
        "OPTIMIZER_SERVICE_REGISTRY_ENABLED": service_settings.service_registry_enabled,
        "OPTIMIZER_SERVICE_REGISTRY_NAME": service_settings.service_registry_name,
        "OPTIMIZER_SERVICE_REGISTRY_SCHEME": service_settings.service_registry_scheme,
        "OPTIMIZER_SERVICE_REGISTRY_HOST": service_settings.service_registry_host,
        "OPTIMIZER_SERVICE_REGISTRY_PORT": service_settings.service_registry_port,
        "OPTIMIZER_SERVICE_REGISTRY_URL": service_settings.service_registry_url or "",
        "OPTIMIZER_SERVICE_REGISTRY_KEY": service_settings.service_registry_key,
        "OPTIMIZER_SERVICE_REGISTRY_HEARTBEAT": service_settings.service_registry_heartbeat,
        "OPTIMIZER_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": service_settings.service_registry_registration_attempts,
        "OPTIMIZER_MARKET_DATA_ROOT": service_settings.market_data_root,
        "OPTIMIZER_MARKET_DATA_DOM_SUBDIR": service_settings.market_data_dom_subdirectory,
        "OPTIMIZER_MARKET_DATA_MIN_POINTS": service_settings.market_data_min_points,
    }

    for key, value in computed_values.items():
        set_value_from_template(config, template_values, key, value)

    shared_env = load_shared_env_values(
        (
            "REDIS_URL",
            "MARIADB_URL",
            "LOG_DIR",
            "LOG_LEVEL",
            "LOG_STREAM",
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
    apply_overrides(config, shared_env)

    apply_root_env_overrides(config)

    def _normalise_redis_url(url: str) -> str:
        p = urlparse(url)
        userinfo = ''
        if p.username:
            userinfo = p.username
        if p.password:
            userinfo = f"{userinfo}:{p.password}" if userinfo else f":{p.password}"
        netloc = f"{userinfo}@redis:6379" if userinfo else "redis:6379"
        path = p.path or "/0"
        scheme = "redis"
        return f"{scheme}://{netloc}{path}"

    base_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    redis_url = base_env.get("REDIS_URL") or config.get("REDIS_URL")
    content = render_env_template(TEMPLATE_PATH, config)
    if redis_url:
        norm = _normalise_redis_url(redis_url)
        content = re.sub(r"^REDIS_URL=.*$", f"REDIS_URL={norm}", content, flags=re.MULTILINE)
    return content


def generate_optimizer_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/optimizer_service.env"),
        help="Path to the environment file to generate (default: config/optimizer_service.env)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    path = generate_optimizer_env(args.output, overwrite=args.overwrite)
    print(f"Generated optimizer service environment file at: {path}")


if __name__ == "__main__":
    main()
