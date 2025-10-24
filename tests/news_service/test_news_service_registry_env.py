from __future__ import annotations

from src.news_service.config import load_settings


def test_news_service_registry_env_overrides(monkeypatch):
    monkeypatch.setenv("NEWS_SERVICE_REGISTRY_ENABLED", "false")
    monkeypatch.setenv("NEWS_SERVICE_REGISTRY_PORT", "9207")
    monkeypatch.setenv("NEWS_SERVICE_REGISTRY_URL", "https://news.example")
    monkeypatch.setenv("NEWS_SERVICE_REGISTRY_DOCKER_HOST", "registry-host")

    load_settings.cache_clear()
    try:
        settings = load_settings()

        assert settings.service_registry.enabled is False
        assert settings.service_registry.port == 9207
        assert settings.service_registry.url == "https://news.example"
        assert settings.service_registry.docker_host == "registry-host"
    finally:
        load_settings.cache_clear()
