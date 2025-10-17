#!/usr/bin/env python3
"""Generate an environment file for the Optimizer service configuration."""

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

from src.ib.config import IBGatewaySettings
from src.optimizer_service.config import load_optimizer_service_settings


def _serialise(values: tuple[str, ...]) -> str:
    if not values:
        return "*"
    return ",".join(values)


def _default_content() -> str:
    env = dict(os.environ)

    service_settings = load_optimizer_service_settings(env)

    shared_env = load_shared_env_values()
    shared_env_with_quotes = load_shared_env_values(
        ("MARIADB_URL",), keep_quotes=True, prefer_env=False
    )
    redis_url = shared_env["REDIS_URL"]
    log_dir = shared_env.get("LOG_DIR", "logs")
    log_level = shared_env.get("LOG_LEVEL", "INFO") or "INFO"
    log_stream = shared_env.get("LOG_STREAM", "1") or "1"

    base_ib = IBGatewaySettings()
    ib_host = shared_env["IB_GATEWAY_HOST"] or base_ib.host
    try:
        ib_port = int(shared_env["IB_GATEWAY_PORT"])
    except (TypeError, ValueError):
        ib_port = base_ib.port
    ib_settings = IBGatewaySettings(host=ib_host, port=ib_port)

    queue_settings = service_settings.queue_settings
    retry_policy = queue_settings.retry_policy
    visibility_timeout = queue_settings.visibility_timeout.total_seconds()

    return (
        dedent(
            f"""
            # Optimizer service environment configuration
            # Generated from scripts/generate_optimizer_env.py
            #
            # Copy this file to `.env.optimizer`（或类似路径）并根据部署环境调整。
            # 服务会读取这些变量构建 FastAPI、队列调度与进度推送设置，
            # 并保留 IB 连接参数便于需要时访问 IB 网关。
            # 参阅 docs/ib_service_client_template.md 与 docs/ib_connection_manager.md
            # 获取 IB 连接的详细说明。

            # FastAPI metadata
            OPTIMIZER_APP_NAME="{service_settings.app_name}"
            OPTIMIZER_APP_VERSION="{service_settings.version}"
            OPTIMIZER_APP_DEBUG={str(service_settings.debug).lower()}
            OPTIMIZER_DOCS_URL="{service_settings.docs_url or '/docs'}"
            OPTIMIZER_REDOC_URL="{service_settings.redoc_url or '/docs'}"
            OPTIMIZER_OPENAPI_URL="{service_settings.openapi_url}"

            # Request correlation
            OPTIMIZER_REQUEST_ID_HEADER="{service_settings.request_id_header}"

            # CORS configuration
            OPTIMIZER_CORS_ENABLED={str(service_settings.cors_enabled).lower()}
            OPTIMIZER_CORS_ALLOW_ORIGINS={_serialise(service_settings.cors_allow_origins)}
            OPTIMIZER_CORS_ALLOW_METHODS={_serialise(service_settings.cors_allow_methods)}
            OPTIMIZER_CORS_ALLOW_HEADERS={_serialise(service_settings.cors_allow_headers)}

            # Redis publish/subscribe channels
            OPTIMIZER_PROGRESS_CHANNEL="{service_settings.progress_channel}"
            OPTIMIZER_RESULT_CHANNEL="{service_settings.result_channel}"
            OPTIMIZER_PUBLISH_PROGRESS={str(service_settings.publish_progress).lower()}
            OPTIMIZER_PUBLISH_RESULTS={str(service_settings.publish_results).lower()}

            # Queue configuration
            OPTIMIZER_QUEUE_NAME="{queue_settings.name}"
            OPTIMIZER_QUEUE_MAX_SIZE={queue_settings.max_size}
            OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT={visibility_timeout}
            OPTIMIZER_QUEUE_MAX_ATTEMPTS={retry_policy.max_attempts}
            OPTIMIZER_QUEUE_BASE_DELAY={retry_policy.base_delay}
            OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER={retry_policy.multiplier}
            OPTIMIZER_QUEUE_MAX_DELAY={retry_policy.max_delay}

            # Strategy discovery
            OPTIMIZER_STRATEGY_OUTPUT_DIR="{service_settings.strategy_output_dir}"
            OPTIMIZER_STRATEGY_PACKAGE="{service_settings.strategy_package}"

            # Worker runtime
            OPTIMIZER_WORKER_CONCURRENCY={service_settings.worker_concurrency}
            OPTIMIZER_WORKER_POLL_INTERVAL={service_settings.worker_poll_interval}

            # Optimizer UI
            OPTIMIZER_UI_ENABLED={str(service_settings.ui_enabled).lower()}
            OPTIMIZER_UI_INDEX_PATH="{service_settings.ui_index_path}"
            OPTIMIZER_UI_COMPARE_PATH="{service_settings.ui_compare_path}"
            OPTIMIZER_UI_STATIC_MOUNT="{service_settings.ui_static_mount}"

            # Service discovery registration
            OPTIMIZER_SERVICE_REGISTRY_ENABLED={str(service_settings.service_registry_enabled).lower()}
            OPTIMIZER_SERVICE_REGISTRY_NAME="{service_settings.service_registry_name}"
            OPTIMIZER_SERVICE_REGISTRY_SCHEME="{service_settings.service_registry_scheme}"
            OPTIMIZER_SERVICE_REGISTRY_HOST="{service_settings.service_registry_host}"
            OPTIMIZER_SERVICE_REGISTRY_PORT={service_settings.service_registry_port}
            OPTIMIZER_SERVICE_REGISTRY_URL="{service_settings.service_registry_url or ''}"
            OPTIMIZER_SERVICE_REGISTRY_KEY="{service_settings.service_registry_key}"
            OPTIMIZER_SERVICE_REGISTRY_HEARTBEAT={service_settings.service_registry_heartbeat}

            # Logging configuration
            LOG_DIR={log_dir}
            LOG_LEVEL={log_level}
            LOG_STREAM={log_stream}

            # Shared directories
            DATA_DIR=data

            # Market data inputs
            OPTIMIZER_MARKET_DATA_ROOT="{service_settings.market_data_root}"
            OPTIMIZER_MARKET_DATA_DOM_SUBDIR="{service_settings.market_data_dom_subdirectory}"
            OPTIMIZER_MARKET_DATA_MIN_POINTS={service_settings.market_data_min_points}

            # Shared Redis connection
            REDIS_URL={redis_url}

            # MariaDB connection (inherits values from the root `.env`)
            MARIADB_URL={shared_env_with_quotes["MARIADB_URL"]}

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
