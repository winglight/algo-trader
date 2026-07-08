"""Generate the Strategy Spec service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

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
    set_value_from_template,
)
from src.strategy_spec_service.config import StrategySpecServiceSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/strategy_spec_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)
    defaults = StrategySpecServiceSettings()
    computed = {
        "STRATEGY_SPEC_APP_NAME": defaults.app_name,
        "STRATEGY_SPEC_APP_VERSION": defaults.version,
        "STRATEGY_SPEC_DOCS_URL": defaults.docs_url or "",
        "STRATEGY_SPEC_REDOC_URL": defaults.redoc_url or "",
        "STRATEGY_SPEC_OPENAPI_URL": defaults.openapi_url,
        "STRATEGY_SPEC_REQUEST_ID_HEADER": defaults.request_id_header,
        "STRATEGY_SPEC_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "STRATEGY_SPEC_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "STRATEGY_SPEC_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "STRATEGY_SPEC_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            defaults.service_registry_host,
            "strategy-spec-service",
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "STRATEGY_SPEC_SERVICE_REGISTRY_URL": defaults.service_registry_url or "",
        "STRATEGY_SPEC_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "STRATEGY_SPEC_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "STRATEGY_SPEC_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": (
            defaults.service_registry_registration_attempts
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_RESTART_MODE": (
            defaults.service_registry_restart_mode or ""
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_CONTAINER": (
            defaults.service_registry_docker_container or ""
        ),
        "STRATEGY_SPEC_SERVICE_REGISTRY_DOCKER_HOST": (
            defaults.service_registry_docker_host or ""
        ),
        "STRATEGY_SPEC_CLOUD_GATEWAY_URL": defaults.cloud_base_url or "",
        "STRATEGY_SPEC_CLOUD_SERVICE_SHARED_SECRET": defaults.cloud_service_shared_secret or "",
        "STRATEGY_SPEC_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": (
            defaults.runtime_heartbeat_interval_seconds
        ),
        "SPEC_RUNTIME_EVALUATION_SCHEDULER_ENABLED": (
            defaults.runtime_evaluation_scheduler_enabled
        ),
        "SPEC_RUNTIME_EVALUATION_SCHEDULER_POLL_INTERVAL_SECONDS": (
            defaults.runtime_evaluation_scheduler_poll_interval_seconds
        ),
        "SERVICE_DISCOVERY_ENABLED": defaults.service_discovery_enabled,
        "SERVICE_DISCOVERY_REGISTRY_KEY": defaults.service_discovery_registry_key,
        "ORDERS_SERVICE_URL": defaults.orders_service_url or "",
        "ORDERS_SERVICE_TIMEOUT": defaults.orders_request_timeout,
    }
    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)
    shared_env = load_shared_env_values(
        ("LOG_DIR", "LOG_LEVEL", "LOG_STREAM", "REDIS_URL", "MARIADB_URL"),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)
    apply_root_env_overrides(config)
    return render_env_template(TEMPLATE_PATH, config)


def generate_strategy_spec_service_env(
    path: Path,
    *,
    overwrite: bool = False,
) -> Path:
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
        default=Path("config/strategy_spec_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()
    path = generate_strategy_spec_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated Strategy Spec service environment file at: {path}")


if __name__ == "__main__":
    main()
