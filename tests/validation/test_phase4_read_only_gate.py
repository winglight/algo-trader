from __future__ import annotations

import socket
import urllib.error

import pytest

from scripts.validation.phase4_read_only_gate import LoopbackClient


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("timed out"),
        urllib.error.URLError(socket.timeout("timed out")),
    ],
)
def test_loopback_client_failure_identifies_route_without_payload(
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
) -> None:
    def fail(*args: object, **kwargs: object) -> object:
        raise failure

    monkeypatch.setattr("urllib.request.urlopen", fail)
    client = LoopbackClient("http://127.0.0.1:8115", timeout=30)

    with pytest.raises(OSError, match=r"read-only request failed for /broker/market/snapshot") as caught:
        client.request(
            "/broker/market/snapshot",
            {"contract": {"symbol": "BTC/USDT"}, "apiKey": "must-not-leak"},
        )

    assert "must-not-leak" not in str(caught.value)
