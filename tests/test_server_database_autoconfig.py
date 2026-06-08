from src.server.application import _auto_configure_database_factory
from src.server.resources import AppResources


def test_server_auto_configures_database_factory_from_env(monkeypatch) -> None:
    created_settings = []

    class _Settings:
        @classmethod
        def from_env(cls, *, env):
            created_settings.append(dict(env))
            return "settings"

    def _create_engine(settings):
        return {"settings": settings}

    monkeypatch.setattr("src.server.application.DatabaseSettings", _Settings)
    monkeypatch.setattr("src.server.application.create_async_engine", _create_engine)

    resources = AppResources()

    _auto_configure_database_factory(
        resources,
        {"MARIADB_URL": "mariadb://user:pass@mariadb:3306/algo_trader"},
    )

    assert created_settings == [
        {"MARIADB_URL": "mariadb://user:pass@mariadb:3306/algo_trader"}
    ]
    assert resources.database_factory is not None
    assert resources.database_factory() == {"settings": "settings"}


def test_server_keeps_provided_database_factory() -> None:
    def _factory():
        return object()

    resources = AppResources(database_factory=_factory)

    _auto_configure_database_factory(
        resources,
        {"MARIADB_URL": "mariadb://user:pass@mariadb:3306/algo_trader"},
    )

    assert resources.database_factory is _factory
