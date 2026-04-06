from __future__ import annotations

from src.audit_service.config import load_audit_service_settings


def test_load_audit_service_settings_uses_local_collector_default(monkeypatch) -> None:
    monkeypatch.delenv("AUDIT_COLLECTOR_URL", raising=False)
    monkeypatch.delenv("SERVICE_WATCHDOG_COLLECTOR_URL", raising=False)

    settings = load_audit_service_settings({})

    assert settings.collector_url == "http://127.0.0.1:8110"


def test_load_audit_service_settings_preserves_explicit_collector_url(monkeypatch) -> None:
    monkeypatch.setenv("AUDIT_COLLECTOR_URL", "http://service-watchdog:8110/")

    settings = load_audit_service_settings({})

    assert settings.collector_url == "http://service-watchdog:8110"
