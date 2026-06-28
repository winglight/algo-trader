from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from src.agents_service.api import websocket_events


class _OneShotListener:
    def __init__(self, message: dict[str, object]) -> None:
        self._message = message
        self._sent = False
        self.closed = False

    def __aiter__(self) -> "_OneShotListener":
        return self

    async def __anext__(self) -> dict[str, object]:
        if not self._sent:
            self._sent = True
            return self._message
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _FakePublisher:
    def __init__(self, message: dict[str, object]) -> None:
        self.message = message
        self.listened_topics: list[str] = []
        self.listener: _OneShotListener | None = None

    async def listen(self, topic: str) -> _OneShotListener:
        self.listened_topics.append(topic)
        self.listener = _OneShotListener(self.message)
        return self.listener


class _FakeWebSocket:
    def __init__(self, publisher: _FakePublisher) -> None:
        self.app = SimpleNamespace(state=SimpleNamespace(event_publisher=publisher))
        self.accepted = False
        self.sent: list[dict[str, object]] = []
        self._received = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive_json(self) -> dict[str, object]:
        if not self._received:
            self._received = True
            return {"action": "subscribe", "topics": ["agents.run"]}
        await asyncio.sleep(0.05)
        raise WebSocketDisconnect()

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent.append(payload)


@pytest.mark.asyncio
async def test_agents_websocket_replays_pubsub_events_to_subscribed_client() -> None:
    publisher = _FakePublisher(
        {
            "runId": "agent-run-1",
            "sessionId": "agent-session-1",
            "run": {"runId": "agent-run-1", "sessionId": "agent-session-1", "status": "failed"},
        }
    )
    websocket = _FakeWebSocket(publisher)

    await websocket_events(websocket)  # type: ignore[arg-type]

    assert websocket.accepted is True
    assert publisher.listened_topics == ["agents.run"]
    assert {"type": "ack", "action": "subscribe", "topics": ["agents.run"]} in websocket.sent
    assert {
        "type": "event",
        "event": "agents.run",
        "payload": publisher.message,
    } in websocket.sent
    assert publisher.listener is not None
    assert publisher.listener.closed is True
