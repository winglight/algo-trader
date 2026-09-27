from src.risk_service.config import load_risk_service_settings


def test_market_data_health_check_interval_is_independent_from_retry_interval() -> None:
    settings = load_risk_service_settings(
        {
            "RISK_MARKET_DATA_RETRY_INTERVAL": "2.5",
            "RISK_MARKET_DATA_HEALTH_CHECK_INTERVAL": "45",
        }
    )

    assert settings.market_data_retry_interval_seconds == 2.5
    assert settings.market_data_health_check_interval_seconds == 45.0


def test_retired_simulation_environment_cannot_enable_a_risk_dependency() -> None:
    settings = load_risk_service_settings({
        "RISK_SIM_SERVICE_NAME": "simulation",
        "RISK_SIM_BASE_URL": "http://retired-service:8111",
        "SIM_SERVICE_ENABLED": "true",
        "SIM_SERVICE_DRY_RUN": "false",
    })
    assert not any(name.startswith(("sim_service_", "sim_rest_")) for name in settings.__dataclass_fields__)
