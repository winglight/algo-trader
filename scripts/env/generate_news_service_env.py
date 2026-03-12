"""Generate the News service environment file from defaults."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import re
from urllib.parse import urlparse
from scripts.env._env_shared import (  # noqa: E402
    apply_overrides,
    apply_root_env_overrides,
    load_env_file,
    load_shared_env_values,
    resolve_service_registry_host,
    render_env_template,
    set_value_from_template,
)
from src.news_service.config import NewsServiceSettings  # noqa: E402

TEMPLATE_PATH = ROOT_DIR / "config/news_service.env.example"


def _default_content() -> str:
    template_values = load_env_file(TEMPLATE_PATH, keep_quotes=True)
    config: dict[str, str] = dict(template_values)

    settings = NewsServiceSettings()
    sources = ",".join(source.source_name for source in settings.ingestion.sources if source.enabled)
    computed = {
        "NEWS_SERVICE_NAMESPACE": settings.namespace,
        "NEWS_SERVICE_API_PREFIX": settings.api_prefix,
        "NEWS_SERVICE_DEFAULT_MODEL_VERSION": settings.default_model_version,
        "NEWS_SERVICE_CORS_ENABLED": settings.cors_enabled,
        "NEWS_SERVICE_CORS_ALLOW_ORIGINS": ",".join(settings.cors_allow_origins),
        "NEWS_SERVICE_CORS_ALLOW_METHODS": ",".join(settings.cors_allow_methods),
        "NEWS_SERVICE_CORS_ALLOW_HEADERS": ",".join(settings.cors_allow_headers),
        "NEWS_SERVICE_CORS_ALLOW_CREDENTIALS": settings.cors_allow_credentials,
        "NEWS_SERVICE_CACHE_PATH": settings.ingestion.cache_path,
        "NEWS_SERVICE_BATCH_SIZE": settings.ingestion.batch_size,
        "NEWS_SERVICE_SOURCES": sources or "",
        "NEWS_SERVICE_SIGNAL_CHANNEL": settings.publisher.signal_channel,
        "NEWS_SERVICE_EVENT_TTL_SECONDS": settings.publisher.event_ttl_seconds,
        "NEWS_SERVICE_CACHE_TTL_SECONDS": settings.inference.cache.ttl_seconds,
        "NEWS_SERVICE_CACHE_MAX_ITEMS": settings.inference.cache.max_items,
        "NEWS_SERVICE_ACTIVATION_CHANNEL": settings.inference.activation_channel,
        "NEWS_SERVICE_MODEL_REGISTRY_PATH": settings.model_registry_path,
        "NEWS_SERVICE_SERVICE_REGISTRY_ENABLED": settings.service_registry.enabled,
        "NEWS_SERVICE_SERVICE_REGISTRY_NAME": settings.service_registry.name,
        "NEWS_SERVICE_SERVICE_REGISTRY_SCHEME": settings.service_registry.scheme,
        "NEWS_SERVICE_SERVICE_REGISTRY_HOST": resolve_service_registry_host(
            settings.service_registry.host,
            "news-service",
        ),
        "NEWS_SERVICE_SERVICE_REGISTRY_REMOTE_IP": settings.service_registry.remote_ip or "",
        "NEWS_SERVICE_SERVICE_REGISTRY_PORT": settings.service_registry.port,
        "NEWS_SERVICE_SERVICE_REGISTRY_URL": settings.service_registry.url or "",
        "NEWS_SERVICE_SERVICE_REGISTRY_KEY": settings.service_registry.key,
        "NEWS_SERVICE_SERVICE_REGISTRY_HEARTBEAT": settings.service_registry.heartbeat,
        "NEWS_SERVICE_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": settings.service_registry.registration_attempts,
        "NEWS_SERVICE_SERVICE_REGISTRY_RESTART_MODE": settings.service_registry.restart_mode or "",
        "NEWS_SERVICE_SERVICE_REGISTRY_DOCKER_CONTAINER": settings.service_registry.docker_container or "",
        "NEWS_SERVICE_SERVICE_REGISTRY_DOCKER_HOST": settings.service_registry.docker_host or "",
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


def generate_news_service_env(path: Path, *, overwrite: bool = False) -> Path:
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
        default=Path("config/news_service.env"),
        help="Output path for the generated environment file",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite the output file if it already exists",
    )
    args = parser.parse_args()

    path = generate_news_service_env(args.output, overwrite=args.overwrite)
    print(f"Generated news service environment file at: {path}")


if __name__ == "__main__":
    main()
