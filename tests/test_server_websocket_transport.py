from __future__ import annotations

import asyncio
import json
import runpy
import socket
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from websockets.exceptions import ConnectionClosedError
from websockets.legacy.client import WebSocketClientProtocol, connect

from src.server.routes import risk, websocket
from src.server.websocket import WebSocketHub


class ClientWithoutControlPong(WebSocketClientProtocol):
    async def pong(self, data: bytes = b"") -> None:
        # Deliver application frames even when a native Pong doesn't reach Uvicorn.
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_keepalive", [True, False], ids=["previous", "container"])
async def test_trading_gateway_keeps_application_heartbeat_without_control_pong(
    monkeypatch, legacy_keepalive: bool,
) -> None:
    with monkeypatch.context() as entrypoint:
        options = {}
        entrypoint.setattr(uvicorn, "run", lambda _app, **kwargs: options.update(kwargs))
        runpy.run_module("src.server", run_name="__main__")

    account_id = "88d5ee41-e5ad-419e-9ff6-a8abbaca229a"
    topic = f"risk.global_halt.{account_id}"

    async def require_account(_request, requested_account):
        assert requested_account == account_id
        return account_id

    async def get_diagnostics(requested_account):
        assert requested_account == account_id
        return SimpleNamespace(model_dump=lambda **_: {"daily_halt": True})

    monkeypatch.setattr(risk, "_require_broker_account", require_account)
    monkeypatch.setattr(websocket, "_authenticate_websocket", lambda *_a, **_k: {"username": "test"})
    app = FastAPI()
    app.include_router(websocket.router)
    app.state.settings = object()
    app.state.auth_optional = True
    app.state.websocket_hub = WebSocketHub()
    app.state.risk_client = SimpleNamespace(get_global_halt_diagnostics=get_diagnostics)

    options.update(factory=False, ws="websockets", lifespan="off", log_level="warning", ws_ping_timeout=0.05)
    if legacy_keepalive:
        options["ws_ping_interval"] = 0.05

    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, **options))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
                async with connect(
                    f"ws://127.0.0.1:{port}/ws/events",
                    create_protocol=ClientWithoutControlPong,
                    ping_interval=None,
                ) as client:
                    assert json.loads(await client.recv())["type"] == "welcome"
                    await client.send(json.dumps({"action": "ping"}))
                    assert json.loads(await client.recv())["type"] == "pong"
                    if legacy_keepalive:
                        with pytest.raises(ConnectionClosedError, match="keepalive ping timeout"):
                            await client.recv()
                    else:
                        await asyncio.sleep(0.2)
                        await client.send(json.dumps({"action": "ping"}))
                        assert json.loads(await client.recv())["type"] == "pong"
                        await client.send(json.dumps({"action": "subscribe", "topics": [topic]}))
                        assert json.loads(await client.recv())["type"] == "ack"
                        event = json.loads(await client.recv())
                        assert event["event"] == topic
                        assert event["payload"] == {"daily_halt": True, "broker_account_id": account_id}
        finally:
            server.should_exit = True
            await task
