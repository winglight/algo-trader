from __future__ import annotations

from datetime import datetime, timezone
import importlib
import os
import time

import pytest


def test_normalise_timestamp_respects_local_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    original_tz = os.environ.get("TZ")

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()

    import src.strategy.routes as routes
    try:
        reloaded = importlib.reload(routes)
        naive = datetime(2024, 6, 1, 12, 0)

        normalized_dt, normalized_text = reloaded._normalise_timestamp(naive)

        assert normalized_dt == datetime(2024, 6, 1, 4, 0, tzinfo=timezone.utc)
        assert normalized_text == "2024-06-01T04:00:00+00:00"
    finally:
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        if hasattr(time, "tzset"):
            time.tzset()
