from __future__ import annotations

from src.news_service.api import (
    _build_timed_out_source_execution,
    _resolve_refresh_fetch_limit,
    _resolve_refresh_source_timeout_seconds,
)
from src.news_service.config import SourceSettings


def test_refresh_timeout_uses_defaults_and_source_override() -> None:
    default_source = SourceSettings(source_id="ib-source", type="ib")
    assert _resolve_refresh_source_timeout_seconds(default_source) == 420.0

    overridden_source = SourceSettings(
        source_id="crawler-source",
        type="web_crawler",
        params={"refresh_timeout_seconds": 75},
    )
    assert _resolve_refresh_source_timeout_seconds(overridden_source) == 75.0

    clamped_source = SourceSettings(
        source_id="crawler-source-max",
        type="web_crawler",
        params={"refresh_timeout_seconds": 9999},
    )
    assert _resolve_refresh_source_timeout_seconds(clamped_source) == 900.0


def test_timed_out_source_execution_uses_effective_timeout() -> None:
    source = SourceSettings(source_id="ib-source", type="ib")
    execution = _build_timed_out_source_execution(source=source, timeout_seconds=65.5)
    assert execution.status == "error"
    assert execution.latency_ms == 65500.0
    assert execution.error_class == "timeout"
    assert execution.error_message == "Source timed out after 65.5 seconds"


def test_refresh_fetch_limit_overfetches_only_for_ib() -> None:
    assert _resolve_refresh_fetch_limit(requested_new_items=20, source_type="ib") == 100
    assert _resolve_refresh_fetch_limit(requested_new_items=40, source_type="IB") == 100
    assert _resolve_refresh_fetch_limit(requested_new_items=20, source_type="web_crawler") == 20
    assert _resolve_refresh_fetch_limit(requested_new_items=20, source_type=None) == 20
