from src.database.settings import DatabaseSettings, RetryPolicy


def test_retry_policy_delays_exponential_backoff():
    policy = RetryPolicy(attempts=4, base_delay=0.1, max_delay=0.5)

    assert policy.delays() == [0.1, 0.2, 0.4, 0.5]


def test_engine_options_map_settings():
    settings = DatabaseSettings(
        dsn="mysql+asyncmy://user:pass@localhost/db",
        pool_size=20,
        max_overflow=5,
        pool_recycle=600,
        echo=True,
    )

    assert settings.engine_options() == {
        "echo": True,
        "pool_size": 20,
        "max_overflow": 5,
        "pool_recycle": 600,
        "pool_pre_ping": True,
    }
