from scripts.env.generate_root_env import (
    _LEGACY_APP_MANAGED_SERVICES,
    _LEGACY_APP_MANAGED_SERVICES_WITH_HYPHEN,
    _apply_legacy_default_migrations,
    generate_root_env,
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


def test_legacy_disabled_broker_switch_defaults_follow_the_new_template() -> None:
    template = {
        "BROKER_ADAPTER_SWITCH_ENABLED": "true",
        "BROKER_ADAPTER_SWITCH_GATE_ENABLED": "true",
        "BROKER_ASSET_CAPABILITY_GATE_ENABLED": "true",
        "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED": "true",
    }
    current = {key: "false" for key in template}

    migrated = _apply_legacy_default_migrations(template, current)

    assert all(key not in migrated for key in template)


def test_new_root_env_enables_the_complete_broker_switch_contract(tmp_path) -> None:
    output = tmp_path / ".env"

    rendered = generate_root_env(output)

    assert "BROKER_ADAPTER_SWITCH_ENABLED=true" in rendered
    assert "BROKER_ADAPTER_SWITCH_GATE_ENABLED=true" in rendered
    assert "BROKER_ASSET_CAPABILITY_GATE_ENABLED=true" in rendered
    assert "VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true" in rendered
