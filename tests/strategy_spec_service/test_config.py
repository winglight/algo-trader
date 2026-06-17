from src.strategy_spec_service.config import load_strategy_spec_service_settings


def test_strategy_spec_studio_base_url_uses_explicit_studio_env() -> None:
    settings = load_strategy_spec_service_settings(
        {
            "STRATEGY_SPEC_STUDIO_BASE_URL": "https://studio.example.com",
            "STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com",
        }
    )

    assert settings.cloud_base_url == "https://studio.example.com"


def test_strategy_spec_studio_base_url_accepts_legacy_cloud_env() -> None:
    settings = load_strategy_spec_service_settings(
        {"STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com"}
    )

    assert settings.cloud_base_url == "https://legacy.example.com"
