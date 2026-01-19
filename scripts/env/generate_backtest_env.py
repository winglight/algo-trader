#!/usr/bin/env python3
"""Generate an environment file for the Backtest service configuration."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from _env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    render_env_template,
    set_value_from_template,
)
from src.backtest_service.settings import BacktestAppSettings  # noqa: E402
from src.redis_client.settings import RedisSettings  # noqa: E402

SERVICE_TEMPLATE_PATH = ROOT_DIR / "config/backtest_service.env.example"
STRATEGY_TEMPLATE_PATH = ROOT_DIR / "config/backtest_strategy.env.example"
DEFAULT_SERVICE_OUTPUT = Path("config/backtest_service.env")
DEFAULT_STRATEGY_OUTPUT = Path("config/backtest_strategy.env")
_SHARED_KEYS = (
    "MARIADB_POOL_SIZE",
    "MARIADB_MAX_OVERFLOW",
    "MARIADB_POOL_RECYCLE",
    "MARIADB_ECHO",
)


def _normalise_bool(value: bool | str | None, *, default: bool) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on", "y"}:
            return "true"
        if lowered in {"0", "false", "no", "off", "n"}:
            return "false"
    if isinstance(value, bool):
        return "true" if value else "false"
    return "true" if default else "false"


def _coerce_value(env: dict[str, str], key: str, fallback: object) -> str:
    candidate = env.get(key)
    if candidate is not None and candidate != "":
        return candidate
    if isinstance(fallback, bool):
        return "true" if fallback else "false"
    return str(fallback)


def _redis_url(settings: RedisSettings, fallback: str | None) -> str:
    if fallback:
        return fallback
    username = settings.extra_options.get("username") if settings.extra_options else None
    credentials = ""
    if username and settings.password:
        credentials = f"{username}:{settings.password}@"
    elif settings.password and not username:
        credentials = f":{settings.password}@"
    elif username and not settings.password:
        credentials = f"{username}@"
    scheme = "rediss" if settings.use_ssl else "redis"
    return f"{scheme}://{credentials}{settings.host}:{settings.port}/{settings.db}"


def _rewrite_mariadb_url(raw: str | None) -> str | None:
    """Rewrite MariaDB/MySQL DSN using username 'backtest' and database 'backtest'.

    Keeps the original scheme, host, port and password. If the input is empty,
    returns it unchanged.
    """
    if not raw:
        return raw
    try:
        p = urlparse(raw)
    except Exception:
        return raw
    if not p.scheme or (not p.scheme.startswith("mariadb") and not p.scheme.startswith("mysql")):
        return raw
    username = "backtest"
    password = p.password
    hostname = p.hostname or "127.0.0.1"
    port = p.port
    # netloc with credentials
    if username and password:
        cred = f"{username}:{password}@"
    elif username and not password:
        cred = f"{username}@"
    elif not username and password:
        cred = f":{password}@"
    else:
        cred = ""
    hostport = hostname if port is None else f"{hostname}:{port}"
    netloc = f"{cred}{hostport}"
    # Force database path to /backtest
    path = "/backtest"
    # Preserve query/fragment
    return urlunparse((p.scheme, netloc, path, "", p.query or "", p.fragment or ""))


def _rewrite_redis_url(raw: str | None, *, db: int = 1) -> str | None:
    """Rewrite Redis DSN to use the provided database index.

    Preserves scheme/credentials/host/port and other query parameters.
    If DSN encodes DB in the path or in the query ('db'), both are normalized
    to the requested index.
    """
    if not raw:
        return raw
    try:
        p = urlparse(raw)
    except Exception:
        return raw
    if not p.scheme.startswith("redis"):
        return raw
    # rebuild netloc keeping username/password
    username = p.username
    password = p.password
    hostname = p.hostname or "127.0.0.1"
    port = p.port
    if username and password:
        cred = f"{username}:{password}@"
    elif username and not password:
        cred = f"{username}@"
    elif not username and password:
        cred = f":{password}@"
    else:
        cred = ""
    hostport = hostname if port is None else f"{hostname}:{port}"
    netloc = f"{cred}{hostport}"
    # normalize query 'db' parameter
    query_pairs = parse_qsl(p.query, keep_blank_values=True)
    normalized_pairs = []
    seen_db = False
    for k, v in query_pairs:
        if k == "db":
            normalized_pairs.append((k, str(db)))
            seen_db = True
        else:
            normalized_pairs.append((k, v))
    if not seen_db and query_pairs:
        # keep other params as-is
        query = urlencode(normalized_pairs)
    else:
        query = urlencode(normalized_pairs) if normalized_pairs else ""
    # path as '/<db>' regardless of original
    path = f"/{db}"
    return urlunparse((p.scheme, netloc, path, "", query, p.fragment or ""))


def _derive_backtest_url(env: dict[str, str], template_defaults: dict[str, str]) -> str:
    host = (env.get("BACKTEST_SERVICE_HOST") or env.get("BACKTEST_STACK_SERVICE_HOST") or "127.0.0.1").strip()
    port = (env.get("BACKTEST_SERVICE_PORT") or env.get("BACKTEST_STACK_SERVICE_PORT") or "8108").strip()
    if not host:
        host = "127.0.0.1"
    if not port:
        port = "8108"
    return f"http://{host}:{port}"


def _build_environment() -> tuple[BacktestAppSettings, dict[str, str]]:
    template_defaults = load_env_file(SERVICE_TEMPLATE_PATH, keep_quotes=False)
    env: dict[str, str] = dict(template_defaults)
    env.update(load_env_file(ROOT_DIR / ".env", keep_quotes=False))
    env.update(dict(os.environ))
    settings = BacktestAppSettings.from_env(env)
    return settings, env


def _default_service_content(
    settings: BacktestAppSettings,
    env: dict[str, str],
) -> str:
    template_values = load_env_file(SERVICE_TEMPLATE_PATH, keep_quotes=True)
    template_defaults = load_env_file(SERVICE_TEMPLATE_PATH, keep_quotes=False)
    config: dict[str, str] = dict(template_values)

    # Apply root .env overrides first so our computed DSNs below take final precedence
    # and will not be clobbered by late-stage overrides.
    apply_root_env_overrides(config)

    db_settings = settings.database
    # Prefer root .env REDIS_URL to avoid template default overriding user config
    redis_url_source = env.get("REDIS_URL") or env.get("BACKTEST_REDIS_URL")
    mariadb_echo_default = template_defaults.get("MARIADB_ECHO", "false")

    # Prefer DSNs from .env; then template; then computed defaults
    raw_mariadb_url = env.get("MARIADB_URL") or template_defaults.get("MARIADB_URL") or db_settings.dsn
    final_mariadb_url = _rewrite_mariadb_url(raw_mariadb_url) or raw_mariadb_url
    raw_redis_url = redis_url_source or template_defaults.get("BACKTEST_REDIS_URL")
    fallback_redis_url = _redis_url(settings.redis, None)
    final_redis_url = _rewrite_redis_url(raw_redis_url or fallback_redis_url, db=1) or fallback_redis_url

    computed_values = {
        "MARIADB_URL": final_mariadb_url,
        "MARIADB_POOL_SIZE": _coerce_value(env, "MARIADB_POOL_SIZE", db_settings.pool_size),
        "MARIADB_MAX_OVERFLOW": _coerce_value(
            env, "MARIADB_MAX_OVERFLOW", db_settings.max_overflow
        ),
        "MARIADB_POOL_RECYCLE": _coerce_value(
            env, "MARIADB_POOL_RECYCLE", db_settings.pool_recycle
        ),
        "MARIADB_ECHO": _normalise_bool(env.get("MARIADB_ECHO"), default=mariadb_echo_default == "true"),
        "BACKTEST_REDIS_URL": final_redis_url,
        "BACKTEST_JWT_SECRET": _coerce_value(env, "BACKTEST_JWT_SECRET", settings.jwt_secret),
        "BACKTEST_REDIS_STATE_PREFIX": _coerce_value(
            env, "BACKTEST_REDIS_STATE_PREFIX", settings.redis_channel_prefix
        ),
        "BACKTEST_ARTIFACT_ROOT": _coerce_value(
            env, "BACKTEST_ARTIFACT_ROOT", settings.artifacts_root
        ),
        "BACKTEST_DOCS_URL": _coerce_value(
            env, "BACKTEST_DOCS_URL", settings.docs_url or template_defaults.get("BACKTEST_DOCS_URL", "/docs")
        ),
        "BACKTEST_OPENAPI_URL": _coerce_value(
            env,
            "BACKTEST_OPENAPI_URL",
            settings.openapi_url or template_defaults.get("BACKTEST_OPENAPI_URL", "/openapi.json"),
        ),
        "BACKTEST_REQUEST_ID_HEADER": _coerce_value(
            env,
            "BACKTEST_REQUEST_ID_HEADER",
            settings.request_id_header,
        ),
    }

    for key, value in computed_values.items():
        set_value_from_template(config, template_values, key, value)

    # Apply shared overrides for pool tuning only (do not replace DSNs we've rewritten)
    shared_env = load_shared_env_values(_SHARED_KEYS, keep_quotes=True, prefer_env=False)
    apply_overrides(config, shared_env)

    return render_env_template(SERVICE_TEMPLATE_PATH, config)


def _default_strategy_content(
    settings: BacktestAppSettings,
    env: dict[str, str],
) -> str:
    template_values = load_env_file(STRATEGY_TEMPLATE_PATH, keep_quotes=True)
    template_defaults = load_env_file(STRATEGY_TEMPLATE_PATH, keep_quotes=False)
    config: dict[str, str] = dict(template_values)

    # Apply root .env overrides first so our computed DSNs below take final precedence
    apply_root_env_overrides(config)

    db_settings = settings.database
    redis_url_source = env.get("REDIS_URL") or env.get("BACKTEST_REDIS_URL")
    mariadb_echo_default = template_defaults.get("MARIADB_ECHO", "false")

    raw_mariadb_url = env.get("MARIADB_URL") or template_defaults.get("MARIADB_URL") or db_settings.dsn
    final_mariadb_url = _rewrite_mariadb_url(raw_mariadb_url) or raw_mariadb_url
    raw_redis_url = redis_url_source or template_defaults.get("REDIS_URL")
    fallback_redis_url = _redis_url(settings.redis, None)
    final_redis_url = _rewrite_redis_url(raw_redis_url or fallback_redis_url, db=1) or fallback_redis_url
    backtest_url = _derive_backtest_url(env, template_defaults)

    computed_values = {
        "REDIS_URL": final_redis_url,
        "MARIADB_URL": final_mariadb_url,
        "MARIADB_POOL_SIZE": _coerce_value(
            env, "MARIADB_POOL_SIZE", db_settings.pool_size
        ),
        "MARIADB_MAX_OVERFLOW": _coerce_value(
            env, "MARIADB_MAX_OVERFLOW", db_settings.max_overflow
        ),
        "MARIADB_POOL_RECYCLE": _coerce_value(
            env, "MARIADB_POOL_RECYCLE", db_settings.pool_recycle
        ),
        "MARIADB_ECHO": _normalise_bool(
            env.get("MARIADB_ECHO"), default=mariadb_echo_default == "true"
        ),
        "DATA_DIR": _coerce_value(
            env, "DATA_DIR", template_defaults.get("DATA_DIR", "data/backtest")
        ),
        "LOG_DIR": _coerce_value(
            env, "LOG_DIR", template_defaults.get("LOG_DIR", "logs")
        ),
        "LOG_LEVEL": _coerce_value(
            env, "LOG_LEVEL", template_defaults.get("LOG_LEVEL", "INFO")
        ),
        "LOG_STREAM": _normalise_bool(
            env.get("LOG_STREAM"), default=template_defaults.get("LOG_STREAM", "true") == "true"
        ),
        "STRATEGY_MARKET_DATA_BASE_URL": backtest_url,
        "STRATEGY_ORDERS_BASE_URL": backtest_url,
    }

    for key, value in computed_values.items():
        set_value_from_template(config, template_values, key, value)

    shared_env = load_shared_env_values(
        (
            "DATA_DIR",
            "LOG_DIR",
            "LOG_LEVEL",
            "LOG_STREAM",
            "MARIADB_POOL_SIZE",
            "MARIADB_MAX_OVERFLOW",
            "MARIADB_POOL_RECYCLE",
            "MARIADB_ECHO",
        ),
        keep_quotes=True,
        prefer_env=False,
    )
    apply_overrides(config, shared_env)

    return render_env_template(STRATEGY_TEMPLATE_PATH, config)


def _ensure_writable(path: Path, *, overwrite: bool) -> None:
    if path.exists() and not overwrite:
        raise SystemExit(
            f"Refusing to overwrite existing file: {path}. Use --overwrite to replace it."
        )


def generate_backtest_service_env(
    path: Path,
    *,
    overwrite: bool = False,
    settings: BacktestAppSettings | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    settings, env = (settings, env) if settings and env else _build_environment()
    _ensure_writable(path, overwrite=overwrite)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _default_service_content(settings, env)
    path.write_text(content, encoding="utf-8")
    return path


def generate_backtest_strategy_env(
    path: Path,
    *,
    overwrite: bool = False,
    settings: BacktestAppSettings | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    settings, env = (settings, env) if settings and env else _build_environment()
    _ensure_writable(path, overwrite=overwrite)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _default_strategy_content(settings, env)
    path.write_text(content, encoding="utf-8")
    return path


def generate_backtest_env(path: Path, *, overwrite: bool = False) -> Path:
    return generate_backtest_service_env(path, overwrite=overwrite)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_SERVICE_OUTPUT,
        help="Path to the environment file to generate (default: config/backtest_service.env)",
    )
    parser.add_argument(
        "--strategy-output",
        type=Path,
        default=DEFAULT_STRATEGY_OUTPUT,
        help=(
            "Path to the strategy environment file to generate "
            "(default: config/backtest_strategy.env)"
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists.",
    )
    args = parser.parse_args()

    settings, env = _build_environment()
    service_path = generate_backtest_service_env(
        args.output, overwrite=args.overwrite, settings=settings, env=env
    )
    strategy_path = generate_backtest_strategy_env(
        args.strategy_output, overwrite=args.overwrite, settings=settings, env=env
    )
    print(f"Generated backtest service environment file at: {service_path}")
    print(f"Generated backtest strategy environment file at: {strategy_path}")


if __name__ == "__main__":
    main()
