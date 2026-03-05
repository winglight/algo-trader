#!/usr/bin/env python3
"""Generate an environment file for the Simulation service configuration."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlparse


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    resolve_service_registry_host,
    render_env_template,
)
from src.sim_service.config import load_sim_service_settings


TEMPLATE_PATH = ROOT_DIR / "config" / "sim_service.env.example"


def _default_content() -> str:
    settings = load_sim_service_settings()
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)

    computed = {
        "SIM_APP_NAME": settings.app_name,
        "SIM_APP_VERSION": settings.version,
        "SIM_APP_DEBUG": settings.debug,
        "SIM_DOCS_URL": settings.docs_url or "/docs",
        "SIM_REDOC_URL": settings.redoc_url or "/docs",
        "SIM_OPENAPI_URL": settings.openapi_url,
        "SIM_REQUEST_ID_HEADER": settings.request_id_header,
        "SIM_DEFAULT_TIMEOUT_MS": settings.default_timeout_ms,
        "SIM_DEFAULT_MC_PATHS": settings.default_mc_paths,
        "SIM_DRY_RUN_DEFAULT": settings.dry_run_default,
        "SIM_SERVICE_REGISTRY_ENABLED": settings.service_registry_enabled,
        "SIM_SERVICE_REGISTRY_NAME": settings.service_registry_name,
        "SIM_SERVICE_REGISTRY_SCHEME": settings.service_registry_scheme,
        "SIM_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry_host,
            "algo-trader-sim",
        ),
        "SIM_SERVICE_REGISTRY_PORT": settings.service_registry_port,
        "SIM_SERVICE_REGISTRY_URL": settings.service_registry_url or "",
        "SIM_SERVICE_REGISTRY_KEY": settings.service_registry_key,
        "SIM_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry_heartbeat,
        "SIM_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry_registration_attempts,
        "SIM_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry_restart_mode or "",
        "SIM_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry_docker_container or "",
        "SIM_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry_docker_host or "",
    }
    for key, value in computed.items():
        config[key] = str(value).lower() if isinstance(value, bool) else str(value)

    shared_env = load_shared_env_values(
        ("LOG_DIR", "LOG_LEVEL", "LOG_STREAM", "DATA_DIR", "REDIS_URL"),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)
    apply_root_env_overrides(config)

    content = render_env_template(TEMPLATE_PATH, config)
    base_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    redis_url = base_env.get("REDIS_URL") or config.get("REDIS_URL")
    if redis_url:
        parsed = urlparse(redis_url.strip('"').strip("'"))
        path = parsed.path or "/0"
        auth = ""
        if parsed.username:
            auth = parsed.username
        if parsed.password:
            auth = f"{auth}:{parsed.password}" if auth else f":{parsed.password}"
        host = "redis"
        netloc = f"{auth}@{host}:6379" if auth else f"{host}:6379"
        normalized = f"redis://{netloc}{path}"
        content = re.sub(r"^REDIS_URL=.*$", f"REDIS_URL={normalized}", content, flags=re.MULTILINE)
    return content


def generate_sim_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_default_content(), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/sim_service.env"),
        help="Path to the environment file to generate (default: config/sim_service.env)",
    )
    parser.add_argument("--overwrite", action="store_true", help="Overwrite the output file if it exists.")
    args = parser.parse_args()
    path = generate_sim_env(args.output, overwrite=args.overwrite)
    print(f"Generated simulation service environment file at: {path}")


if __name__ == "__main__":
    main()
