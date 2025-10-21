from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, date, time, timezone, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from uuid import uuid4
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
            "delta": timedelta(minutes=5),
        }
    )

    decoded = deserialize_message(payload)
    assert decoded == {
        "as_of": "2025-10-21",
        "at": "05:19:52.480828",
        "delta": 300.0,
    }


def test_serialize_message_handles_misc_types():
    class Sample(Enum):
        VALUE = "value"

    @dataclass
    class Payload:
        created_at: datetime

    unique = uuid4()
    timestamp = datetime(2025, 10, 21, tzinfo=timezone.utc)
    payload_instance = Payload(timestamp)
    payload = serialize_message(
        {
            "enum": Sample.VALUE,
            "decimal": Decimal("10.5"),
            "uuid": unique,
            "path": Path("/tmp/example.txt"),
            "dataclass": payload_instance,
            "set": {1, 2},
            "bytes": b"hello",
        }
    )

    decoded = deserialize_message(payload)
    assert decoded["enum"] == "value"
    assert decoded["decimal"] == pytest.approx(10.5)
    assert decoded["uuid"] == str(unique)
    assert decoded["path"] == "/tmp/example.txt"
    assert decoded["dataclass"]["created_at"] == timestamp.isoformat()
    assert sorted(decoded["set"]) == [1, 2]
    assert decoded["bytes"] == "hello"


def test_serialize_message_raises_for_unknown_types():
    with pytest.raises(MessageEncodingError):
        serialize_message({"unsupported": object()})
