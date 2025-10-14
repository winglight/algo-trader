from fastapi.testclient import TestClient

from src.strategy_service.application import create_app
from src.strategy_service.config import StrategyServiceSettings


def test_create_app_auto_configures_risk_repository(monkeypatch) -> None:
    monkeypatch.setenv("MARIADB_URL", "sqlite:///:memory:")
    monkeypatch.delenv("STRATEGY_AUTO_CONFIGURE_DATABASE", raising=False)

    settings = StrategyServiceSettings()
    app = create_app(settings=settings)

    with TestClient(app) as client:
        assert client.app.state.strategy_risk_repository is not None
        assert (
            client.app.state.strategy_risk_repository
            is client.app.state.strategy_resources.risk_repository
        )
