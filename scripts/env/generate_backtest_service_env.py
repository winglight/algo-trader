"""Generate the Backtest service environment file from defaults."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

TEMPLATE_PATH = ROOT_DIR / "config/backtest_service.env.example"
from scripts.env._env_shared import (  # noqa: E402
    _strip_surrounding_quotes,
    apply_docker_connection_overrides,
    apply_root_env_overrides,
    load_env_file,
    render_env_template,
    resolve_ib_gateway_host,
    resolve_service_base_url,
    resolve_service_registry_host,
    set_value_from_template,
)
from src.backtest_service.config import load_settings  # noqa: E402


def _merge_url(base_url: str | None, template_url: str | None) -> str | None:
    base_value = _strip_surrounding_quotes(str(base_url)) if base_url else None
    template_value = (
        _strip_surrounding_quotes(str(template_url)) if template_url else None
    )
    if not base_value:
        return template_value
    if not template_value:
        return base_value
    base = urlparse(base_value)
    template = urlparse(template_value)
    username = template.username if template.username is not None else base.username
    password = base.password if base.password is not None else template.password
    hostname = base.hostname or template.hostname
    port = base.port or template.port
    netloc = hostname or ""
    if username is not None or password is not None:
        auth = username or ""
        if password is not None:
            auth = f"{auth}:{password}" if auth else f":{password}"
        netloc = f"{auth}@{netloc}" if netloc else auth
    if port:
        netloc = f"{netloc}:{port}" if netloc else f":{port}"
    return urlunparse(
        base._replace(
            netloc=netloc,
            path=template.path or base.path,
            params=base.params,
            query=base.query or template.query,
            fragment=base.fragment,
        )
    )


def generate_backtest_service_env(path: Path, *, overwrite: bool = False) -> Path:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config = dict(template_values)
    apply_root_env_overrides(config)
    settings = load_settings()
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_NAME",
        settings.service_name,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_HOST",
        settings.host,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_PORT",
        settings.port,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_MARKET_DATA_SERVICE_URL",
        resolve_service_base_url(
            settings.market_data_service_url or "",
            "market-data-service",
            8102,
        )
        or "",
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_ENABLED",
        settings.service_registry_enabled,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_NAME",
        settings.service_registry_name,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_SCHEME",
        settings.service_registry_scheme,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_HOST",
        resolve_service_registry_host(
            settings.service_registry_host,
            "backtest-service",
        ),
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_PORT",
        settings.service_registry_port,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_URL",
        settings.service_registry_url or "",
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_KEY",
        settings.service_registry_key,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_HEARTBEAT",
        settings.service_registry_heartbeat,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
        settings.service_registry_registration_attempts,
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_RESTART_MODE",
        settings.service_registry_restart_mode or "",
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_DOCKER_CONTAINER",
        settings.service_registry_docker_container or "",
    )
    set_value_from_template(
        config,
        template_values,
        "BACKTEST_SERVICE_REGISTRY_DOCKER_HOST",
        settings.service_registry_docker_host or "",
    )
    project_env = load_env_file(ROOT_DIR / ".env", keep_quotes=True)
    backtest_redis_source = (
        os.environ.get("BACKTEST_REDIS_URL")
        or project_env.get("BACKTEST_REDIS_URL")
        or project_env.get("REDIS_URL")
    )
    backtest_redis = _merge_url(
        backtest_redis_source, template_values.get("BACKTEST_REDIS_URL")
    )
    if backtest_redis:
        config["BACKTEST_REDIS_URL"] = backtest_redis
    else:
        template_redis = template_values.get("BACKTEST_REDIS_URL")
        if template_redis:
            config["BACKTEST_REDIS_URL"] = template_redis
    backtest_mariadb_source = (
        os.environ.get("BACKTEST_MARIADB_URL")
        or project_env.get("BACKTEST_MARIADB_URL")
        or project_env.get("MARIADB_URL")
    )
    backtest_mariadb = _merge_url(
        backtest_mariadb_source, template_values.get("BACKTEST_MARIADB_URL")
    )
    if backtest_mariadb:
        config["BACKTEST_MARIADB_URL"] = backtest_mariadb
    else:
        template_mariadb = template_values.get("BACKTEST_MARIADB_URL")
        if template_mariadb:
            config["BACKTEST_MARIADB_URL"] = template_mariadb
    ib_host = resolve_ib_gateway_host(project_env.get("IB_GATEWAY_HOST"))
    if ib_host:
        config["IB_GATEWAY_HOST"] = ib_host
    ib_port = project_env.get("IB_GATEWAY_PORT")
    if ib_port:
        config["IB_GATEWAY_PORT"] = ib_port
    apply_docker_connection_overrides(
        config,
        template_values,
        redis_keys=("BACKTEST_REDIS_URL",),
        mariadb_keys=("BACKTEST_MARIADB_URL",),
        service_url_map={
            "BACKTEST_MARKET_DATA_SERVICE_URL": ("market-data-service", 8102),
        },
    )
    rendered = render_env_template(TEMPLATE_PATH, config)
    path.write_text(rendered, encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("config/backtest_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_backtest_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated backtest service environment file at: {path}")


if __name__ == "__main__":
    main()
