from src.strategy_spec_service.config import load_strategy_spec_service_settings


def test_strategy_spec_cloud_base_url_ignores_explicit_studio_env() -> None:
    settings = load_strategy_spec_service_settings(
        {
            "STRATEGY_SPEC_STUDIO_BASE_URL": "https://studio.example.com",
            "STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com",
        }
    )

    assert settings.cloud_base_url == "https://ati.broyustudio.com"
    assert settings.cloud_studio_base_url == "https://ati-studio.broyustudio.com"


def test_strategy_spec_cloud_base_url_ignores_legacy_cloud_env() -> None:
    settings = load_strategy_spec_service_settings(
        {"STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com"}
    )

    assert settings.cloud_base_url == "https://ati.broyustudio.com"
    assert settings.cloud_studio_base_url == "https://ati-studio.broyustudio.com"


def test_strategy_spec_cloud_base_url_allows_deployment_internal_gateway() -> None:
    settings = load_strategy_spec_service_settings(
        {"ATI_CLOUD_GATEWAY_INTERNAL_URL": "http://cloud-gateway:8200/"}
    )

    assert settings.cloud_base_url == "http://cloud-gateway:8200"
    assert settings.cloud_studio_base_url == "http://cloud-gateway:8200"
