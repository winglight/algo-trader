import json
from types import SimpleNamespace
import pytest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from src.server.routes import system

@pytest.mark.asyncio
async def test_log_events_forward_cursor_and_stop_when_client_disconnects(monkeypatch):
    @asynccontextmanager
    async def changes(*args):
        yield SimpleNamespace(wait=AsyncMock())
    monkeypatch.setattr('src.server.log_changes.log_changes',changes)
    cursors = []
    checks = iter([False, False, True])
    async def disconnected():
        return next(checks)
    async def tail(request, cursor, *args):
        cursors.append(cursor)
        return {"entries": [{"sequence": len(cursors)}], "latest_sequence": len(cursors), "has_more": True}
    monkeypatch.setattr(system, "stream_logs", tail)
    request = SimpleNamespace(is_disconnected=disconnected)
    response = await system.log_events(request, after_sequence=0, limit=10, levels=[], start=None, end=None, search=None, module="all")
    frames = [frame async for frame in response.body_iterator]
    assert response.media_type == "text/event-stream"
    assert response.headers["x-accel-buffering"] == "no"
    assert [json.loads(frame.removeprefix("data: "))["latest_sequence"] for frame in frames] == [1, 2]
    assert cursors[:2] == [0, 1]
