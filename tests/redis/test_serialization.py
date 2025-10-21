from __future__ import annotations

from datetime import datetime, date, time, timezone
import pytest

from src.redis_client.serialization import (
    MessageEncodingError,
    deserialize_message,
    serialize_message,
)


def test_serialize_message_formats_datetime_objects():
    timestamp = datetime(2025, 10, 21, 5, 19, 52, 480828, tzinfo=timezone.utc)
    payload = serialize_message({"created_at": timestamp})

    assert deserialize_message(payload) == {
        "created_at": timestamp.isoformat(),
    }


def test_serialize_message_formats_date_and_time():
    payload = serialize_message(
        {
            "as_of": date(2025, 10, 21),
            "at": time(5, 19, 52, 480828),
        }
    )

    decoded = deserialize_message(payload)
    assert decoded == {
        "as_of": "2025-10-21",
        "at": "05:19:52.480828",
    }


def test_serialize_message_raises_for_unknown_types():
    with pytest.raises(MessageEncodingError):
        serialize_message({"unsupported": {1, 2, 3}})
