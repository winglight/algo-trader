from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.screeners.runtime import (
    CandidateMembership,
    EvaluationStatus,
    HighOfDayDetector,
    SessionWindow,
    evaluate_filters,
)


def test_session_window_honors_dst_weekends_and_us_equity_holidays() -> None:
    window = SessionWindow.from_definition(
        timezone_name="America/New_York",
        session_start="04:00",
        session_end="16:00",
    )

    assert window.is_active(datetime(2026, 3, 6, 9, 0, tzinfo=timezone.utc))
    assert window.is_active(datetime(2026, 3, 9, 8, 0, tzinfo=timezone.utc))
    assert not window.is_active(datetime(2026, 3, 7, 15, 0, tzinfo=timezone.utc))
    assert not window.is_active(datetime(2026, 7, 4, 15, 0, tzinfo=timezone.utc))
    assert not window.is_active(datetime(2026, 3, 9, 7, 59, tzinfo=timezone.utc))


def test_multi_source_intersection_uses_ttl_and_cancels_exit_on_reentry() -> None:
    membership = CandidateMembership(("gainers", "volume"), ttl_seconds=30)
    now = datetime(2026, 8, 11, 13, 30, tzinfo=timezone.utc)
    a = {"symbolKey": "conid:1", "symbol": "AAA", "rank": 1, "contract": {}}
    b = {"symbolKey": "conid:2", "symbol": "BBB", "rank": 2, "contract": {}}

    assert membership.replace_source("gainers", (a, b), received_at=now).entered == ()
    delta = membership.replace_source("volume", (a,), received_at=now)
    assert delta.entered == ("conid:1",)
    assert [item.symbol for item in membership.active()] == ["AAA"]

    delta = membership.replace_source("volume", (), received_at=now + timedelta(seconds=1))
    assert delta.pending_exit == ("conid:1",)
    assert membership.expire(now + timedelta(seconds=20)) == ()

    delta = membership.replace_source(
        "volume", (a,), received_at=now + timedelta(seconds=21)
    )
    assert delta.reentered == ("conid:1",)
    assert membership.expire(now + timedelta(seconds=60)) == ()

    membership.replace_source("volume", (), received_at=now + timedelta(seconds=61))
    expired = membership.expire(now + timedelta(seconds=92))
    assert [item.symbol_key for item in expired] == ["conid:1"]
    assert membership.active() == ()


def test_filter_evaluation_keeps_pending_distinct_from_fail_and_error() -> None:
    conditions = (
        {"fieldKey": "price", "operator": "GTE", "value": 2},
        {"fieldKey": "relative_volume", "operator": "GTE", "value": 5},
    )
    assert evaluate_filters({"price": 10}, conditions).status is EvaluationStatus.PENDING
    assert (
        evaluate_filters({"price": 1}, conditions).status is EvaluationStatus.FAIL
    )
    assert (
        evaluate_filters(
            {"price": 10},
            ({"fieldKey": "price", "operator": "INVALID", "value": 2},),
        ).status
        is EvaluationStatus.ERROR
    )
    assert (
        evaluate_filters(
            {"price": 10, "relative_volume": 5}, conditions
        ).status
        is EvaluationStatus.PASS
    )


def test_hod_requires_history_seed_and_applies_break_cooldown_and_repeat() -> None:
    start = datetime(2026, 8, 11, 13, 30, tzinfo=timezone.utc)
    detector = HighOfDayDetector(
        definition_id="small-cap-hod",
        session_id="2026-08-11",
        min_break_pct=0,
        cooldown_seconds=60,
    )

    pending = detector.update(
        "conid:1", price=10, occurred_at=start, source_sequence=1
    )
    assert pending.status is EvaluationStatus.PENDING
    assert pending.code == "screener_hod_history_seed_pending"

    detector.seed("conid:1", 10)
    assert (
        detector.update(
            "conid:1", price=10, occurred_at=start, source_sequence=2
        ).event
        is None
    )
    first = detector.update(
        "conid:1", price=10.01, occurred_at=start, source_sequence=3
    )
    assert first.event is not None
    assert first.event.previous_high == 10
    assert first.event.current_high == 10.01

    cooldown = detector.update(
        "conid:1",
        price=10.02,
        occurred_at=start + timedelta(seconds=30),
        source_sequence=4,
    )
    assert cooldown.event is None
    assert cooldown.code == "screener_hod_cooldown_active"

    repeated = detector.update(
        "conid:1",
        price=10.03,
        occurred_at=start + timedelta(seconds=61),
        source_sequence=5,
    )
    assert repeated.event is not None
    assert repeated.event.previous_high == 10.02
    assert repeated.event.source_sequence == 5
    assert repeated.event.event_id != first.event.event_id
