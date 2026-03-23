"""Generate the Audit service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_docker_connection_overrides,
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    resolve_service_base_url,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.audit_service.config import load_audit_service_settings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/audit_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)

    settings = load_audit_service_settings()
    computed = {
        "AUDIT_APP_NAME": settings.app_name,
        "AUDIT_APP_VERSION": settings.version,
        "AUDIT_DOCS_URL": settings.docs_url or "",
        "AUDIT_REDOC_URL": settings.redoc_url or "",
        "AUDIT_OPENAPI_URL": settings.openapi_url or "",
        "AUDIT_API_PREFIX": settings.api_prefix,
        "AUDIT_EVENTS_RETENTION_LIMIT": settings.events_retention_limit,
        "AUDIT_MAX_INGEST_BATCH": settings.max_ingest_batch,
        "AUDIT_AI_REPORT_MAX_EVENTS": settings.ai_report_max_events,
        "AUDIT_COLLECTOR_URL": resolve_service_base_url(
            settings.collector_url or "",
            "service-watchdog",
            8110,
        )
        or "",
        "AUDIT_API_SERVICE_URL": resolve_service_base_url(
            settings.api_service_url or "",
            "backend",
            8000,
        )
        or "",
        "AUDIT_ORDERS_SERVICE_URL": resolve_service_base_url(
            settings.orders_service_url or "",
            "orders-service",
            8101,
        )
        or "",
        "AUDIT_ACCOUNT_SERVICE_URL": resolve_service_base_url(
            settings.account_service_url or "",
            "account-service",
            8100,
        )
        or "",
        "AUDIT_COLLECTOR_TIMEOUT_SECONDS": settings.collector_timeout_seconds,
        "AUDIT_API_TIMEOUT_SECONDS": settings.api_timeout_seconds,
        "AUDIT_LLM_API_TIMEOUT_SECONDS": settings.llm_api_timeout_seconds,
        "AUDIT_API_AUTH_TOKEN": settings.api_auth_token or "",
        "AUDIT_SERVICE_REGISTRY_ENABLED": settings.service_registry_enabled,
        "AUDIT_SERVICE_REGISTRY_NAME": settings.service_registry_name,
        "AUDIT_SERVICE_REGISTRY_SCHEME": settings.service_registry_scheme,
        "AUDIT_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry_host,
            "audit-service",
        ),
        "AUDIT_SERVICE_REGISTRY_PORT": settings.service_registry_port,
        "AUDIT_SERVICE_REGISTRY_URL": settings.service_registry_url or "",
        "AUDIT_SERVICE_REGISTRY_KEY": settings.service_registry_key,
        "AUDIT_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry_heartbeat,
        "AUDIT_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry_registration_attempts,
        "AUDIT_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry_restart_mode
        or "",
        "AUDIT_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry_docker_container
        or "",
        "AUDIT_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry_docker_host
        or "",
    }

    for key, value in computed.items():
        set_value_from_template(config, template_values, key, value)

    shared_env = load_shared_env_values(
        ("LOG_DIR", "LOG_LEVEL", "LOG_STREAM", "REDIS_URL"),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)
    apply_root_env_overrides(config)
    apply_docker_connection_overrides(config, template_values, redis_keys=("REDIS_URL",))
    return render_env_template(TEMPLATE_PATH, config)


def generate_audit_service_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/audit_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_audit_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated audit service environment file at: {path}")


if __name__ == "__main__":
    main()
