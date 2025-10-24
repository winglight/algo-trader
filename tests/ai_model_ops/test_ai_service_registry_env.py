from __future__ import annotations

from src.ai_model_ops import dependencies


def test_service_registry_env_overrides(monkeypatch):
    monkeypatch.setenv("AI_MODEL_OPS_SERVICE_REGISTRY_ENABLED", "0")
    monkeypatch.setenv("AI_MODEL_OPS_SERVICE_REGISTRY_HOST", "0.0.0.0")
    monkeypatch.setenv("AI_MODEL_OPS_SERVICE_REGISTRY_PORT", "9106")
    monkeypatch.setenv("AI_MODEL_OPS_SERVICE_REGISTRY_URL", "http://example.test:9000")
    monkeypatch.setenv("AI_MODEL_OPS_SERVICE_REGISTRY_RESTART_MODE", "always")

    dependencies._get_container.cache_clear()
    try:
        settings = dependencies._build_settings()

        assert settings.service_registry.enabled is False
        assert settings.service_registry.host == "0.0.0.0"
        assert settings.service_registry.port == 9106
        assert settings.service_registry.url == "http://example.test:9000"
        assert settings.service_registry.restart_mode == "always"
    finally:
        dependencies._get_container.cache_clear()
