from src.strategy_spec_service.config import load_strategy_spec_service_settings


def test_strategy_spec_cloud_base_url_ignores_explicit_studio_env() -> None:
    settings = load_strategy_spec_service_settings(
        {
            "STRATEGY_SPEC_STUDIO_BASE_URL": "https://studio.example.com",
            "STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com",
        }
    )

    assert settings.cloud_base_url == "https://ati-gateway.broyustudio.com"


def test_strategy_spec_cloud_base_url_ignores_legacy_cloud_env() -> None:
    settings = load_strategy_spec_service_settings(
        {"STRATEGY_SPEC_CLOUD_BASE_URL": "https://legacy.example.com"}
    )

    assert settings.cloud_base_url == "https://ati-gateway.broyustudio.com"


def test_strategy_spec_cloud_base_url_allows_deployment_internal_gateway() -> None:
    settings = load_strategy_spec_service_settings(
        {"ATI_CLOUD_GATEWAY_INTERNAL_URL": "http://cloud-gateway:8200/"}
    )

    assert settings.cloud_base_url == "http://cloud-gateway:8200"


def test_ml_inference_runtime_uses_internal_container_service_url() -> None:
    settings = load_strategy_spec_service_settings({})

    assert settings.ml_inference_runtime_url == "http://ml-inference-runtime:8120"
    assert settings.ml_inference_runtime_timeout == 5.0


def test_ml_inference_runtime_can_be_explicitly_disabled() -> None:
    settings = load_strategy_spec_service_settings(
        {"ML_INFERENCE_RUNTIME_URL": "", "ML_INFERENCE_RUNTIME_TIMEOUT": "0.1"}
    )

    assert settings.ml_inference_runtime_url is None
    assert settings.ml_inference_runtime_timeout == 0.5
