"""Generate the Agents service environment file from defaults."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    apply_docker_connection_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
    resolve_service_registry_host,
)
from src.agents_service.config import AgentsServiceSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/agents_service.env.example"
_TRUTHY = {"1", "true", "yes", "on"}


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)
    defaults = AgentsServiceSettings()
    strategy_studio_url = (
        "http://strategy-studio-service:8112"
        if os.environ.get("DOCKER_CONTAINER", "").strip().lower() in _TRUTHY
        else defaults.strategy_studio_url
    )
    computed = {
        "AGENTS_APP_NAME": defaults.app_name,
        "AGENTS_APP_VERSION": defaults.version,
        "AGENTS_DOCS_URL": defaults.docs_url or "",
        "AGENTS_REDOC_URL": defaults.redoc_url or "",
        "AGENTS_OPENAPI_URL": defaults.openapi_url,
        "AGENTS_REQUEST_ID_HEADER": defaults.request_id_header,
        "AGENTS_DATA_PATH": defaults.data_path,
        "AGENTS_LOG_DIR": defaults.log_dir,
        "AGENTS_AUDIT_ENABLED": defaults.audit_enabled,
        "AGENTS_GUEST_ACCESS_ENABLED": defaults.guest_access_enabled,
        "AGENTS_DEFAULT_AGENT": defaults.default_agent,
        "AGENTS_STRATEGY_STUDIO_URL": strategy_studio_url,
        "AGENTS_LLM_PROVIDER_CONFIG_PATH": defaults.llm_provider_config_path,
        "AGENTS_PROMPT_TEMPLATES_PATH": defaults.prompt_templates_path,
        "AGENTS_CHAT_SESSION_PATH": defaults.chat_session_path,
        "AGENTS_ACTION_RUN_PATH": defaults.action_run_path,
        "AGENTS_AGENT_REGISTRY_PATH": defaults.agent_registry_path,
        "AGENTS_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "AGENTS_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "AGENTS_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "AGENTS_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            defaults.service_registry_host,
            "agents-service",
        ),
        "AGENTS_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "AGENTS_SERVICE_REGISTRY_URL": defaults.service_registry_url or "",
        "AGENTS_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "AGENTS_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "AGENTS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": defaults.service_registry_registration_attempts,
        "AGENTS_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode or "",
        "AGENTS_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container or "",
        "AGENTS_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host or "",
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
    apply_docker_connection_overrides(
        config,
        template_values,
        redis_keys=("REDIS_URL",),
        mariadb_keys=("MARIADB_URL",),
    )
    return render_env_template(TEMPLATE_PATH, config)


def generate_agents_service_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_default_content(), encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("config/agents_service.env"))
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    path = generate_agents_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated Agents service environment file at: {path}")


if __name__ == "__main__":
    main()
