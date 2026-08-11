"""Vendor-neutral Broker Runner stream consumption checks."""

from __future__ import annotations

from collections.abc import Mapping


class ScreenerStreamSequenceError(RuntimeError):
    code = "screeners_stream_sequence_gap"


class StreamSequenceTracker:
    def __init__(self) -> None:
        self._last: dict[str, int] = {}

    def accept(self, envelope: Mapping[str, object]) -> None:
        stream_id = str(envelope.get("stream_id") or "").strip()
        sequence = int(envelope.get("sequence") or 0)
        if not stream_id or sequence <= 0:
            raise ScreenerStreamSequenceError("Invalid Broker Runner stream identity")
        previous = self._last.get(stream_id)
        if previous is not None and sequence != previous + 1:
            raise ScreenerStreamSequenceError(
                f"Broker Runner stream sequence gap: expected {previous + 1}, got {sequence}"
            )
        self._last[stream_id] = sequence
