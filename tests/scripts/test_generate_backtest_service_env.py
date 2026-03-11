from __future__ import annotations

from scripts.env.generate_backtest_service_env import _merge_url


def test_merge_url_preserves_password_only_redis_auth() -> None:
    merged = _merge_url(
        "redis://:secret@redis:6379/0?socket_timeout=10.0",
        "redis://:password@redis:6379/8",
    )

    assert merged == "redis://:secret@redis:6379/8?socket_timeout=10.0"
