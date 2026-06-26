from scripts.env.generate_root_env import (
    _LEGACY_APP_MANAGED_SERVICES,
    _LEGACY_APP_MANAGED_SERVICES_WITH_HYPHEN,
    _apply_legacy_default_migrations,
)


def test_legacy_defaults_are_removed_for_template_refresh() -> None:
    template = {"APP_MANAGED_SERVICES": "new-template-value"}
    current = {
        "APP_MANAGED_SERVICES": _LEGACY_APP_MANAGED_SERVICES,
        "CUSTOM_FLAG": "1",
    }

    migrated = _apply_legacy_default_migrations(template, current)

    assert "APP_MANAGED_SERVICES" not in migrated
    assert migrated["CUSTOM_FLAG"] == "1"


def test_hyphenated_legacy_defaults_are_removed_for_template_refresh() -> None:
    template = {"APP_MANAGED_SERVICES": "new-template-value"}
    current = {
        "APP_MANAGED_SERVICES": _LEGACY_APP_MANAGED_SERVICES_WITH_HYPHEN,
        "CUSTOM_FLAG": "1",
    }

    migrated = _apply_legacy_default_migrations(template, current)

    assert "APP_MANAGED_SERVICES" not in migrated
    assert migrated["CUSTOM_FLAG"] == "1"


def test_custom_app_managed_services_is_preserved() -> None:
    template = {"APP_MANAGED_SERVICES": "new-template-value"}
    custom_value = (
        "api|http://localhost:8000/healthz|./scripts/run/backend.sh restart api||restart_mode=command;"
        "market-data|http://localhost:8102/healthz|./scripts/run/backend.sh restart market-data||restart_mode=command;"
        "strategy|http://localhost:8104/healthz|./scripts/run/backend.sh restart strategy||restart_mode=command;"
        "custom|http://localhost:9999/healthz|./scripts/restart-custom.sh||restart_mode=command"
    )
    current = {"APP_MANAGED_SERVICES": custom_value}

    migrated = _apply_legacy_default_migrations(template, current)

    assert migrated["APP_MANAGED_SERVICES"] == custom_value
    assert migrated["APP_MANAGED_SERVICES"] != _LEGACY_APP_MANAGED_SERVICES
