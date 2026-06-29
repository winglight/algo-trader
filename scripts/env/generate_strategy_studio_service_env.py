"""Generate the Strategy Studio service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_cloud_connection_overrides,
    load_env_file,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.strategy_studio_service.config import StrategyStudioServiceSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/strategy_studio_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)
    defaults = StrategyStudioServiceSettings()
    computed = {
        "STRATEGY_STUDIO_APP_NAME": defaults.app_name,
        "STRATEGY_STUDIO_APP_VERSION": defaults.version,
        "STRATEGY_STUDIO_DOCS_URL": defaults.docs_url or "",
        "STRATEGY_STUDIO_REDOC_URL": defaults.redoc_url or "",
        "STRATEGY_STUDIO_OPENAPI_URL": defaults.openapi_url or "",
        "STRATEGY_STUDIO_API_PREFIX": defaults.api_prefix,
        "STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT": defaults.market_data_request_timeout,
        "STRATEGY_STUDIO_SIGNAL_CHANNEL": defaults.signal_channel,
        "STRATEGY_STUDIO_STAGE_JOB_CHANNEL": defaults.stage_job_channel,
        "STRATEGY_STUDIO_WORKFLOW_RUN_CHANNEL": defaults.workflow_run_channel,
        "STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE": defaults.coded_signal_execution_mode,
        "STRATEGY_STUDIO_WORKER_CONTAINER_MODE": defaults.worker_container_mode,
        "STRATEGY_STUDIO_WORKER_IMAGE": defaults.worker_image or "",
        "STRATEGY_STUDIO_WORKER_NETWORK": defaults.worker_network or "",
        "STRATEGY_STUDIO_WORKER_MEMORY": defaults.worker_memory,
        "STRATEGY_STUDIO_WORKER_CPUS": defaults.worker_cpus,
        "STRATEGY_STUDIO_WORKER_PIDS_LIMIT": defaults.worker_pids_limit,
        "STRATEGY_STUDIO_WORKER_MOUNT_APP": defaults.worker_mount_app,
        "STRATEGY_STUDIO_WORKER_POOL_ENABLED": defaults.worker_pool_enabled,
        "STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT": defaults.worker_pool_container_count,
        "STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY": defaults.worker_pool_container_concurrency,
        "STRATEGY_STUDIO_WORKER_POOL_BASE_URL_TEMPLATE": defaults.worker_pool_base_url_template,
        "STRATEGY_STUDIO_SERVICE_DISCOVERY_ENABLED": defaults.service_discovery_enabled,
        "STRATEGY_STUDIO_SERVICE_DISCOVERY_REGISTRY_KEY": defaults.service_discovery_registry_key,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            defaults.service_registry_host,
            "strategy-studio-service",
        ),
        "STRATEGY_STUDIO_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_URL": defaults.service_registry_url or "",
        "STRATEGY_STUDIO_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": defaults.service_registry_registration_attempts,
        "STRATEGY_STUDIO_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode
        or "",
        "STRATEGY_STUDIO_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container
        or "",
        "STRATEGY_STUDIO_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host
        or "",
    }
    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)
    apply_cloud_connection_overrides(config, template_values)
    return render_env_template(TEMPLATE_PATH, config)


def generate_strategy_studio_service_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/strategy_studio_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()
    path = generate_strategy_studio_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated Strategy Studio service environment file at: {path}")


if __name__ == "__main__":
    main()
