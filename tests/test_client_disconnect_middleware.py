from types import SimpleNamespace

import pytest

from src.server.middleware import _call_next_allowing_client_disconnect


class _Request:
    method = "GET"
    url = SimpleNamespace(path="/api/license/cloud/account-summary")

    def __init__(self, *, disconnected: bool) -> None:
        self._disconnected = disconnected

    async def is_disconnected(self) -> bool:
        return self._disconnected


async def _no_response(_request):
    raise RuntimeError("No response returned.")


@pytest.mark.asyncio
async def test_disconnected_client_does_not_escape_as_server_error() -> None:
    response = await _call_next_allowing_client_disconnect(
        _Request(disconnected=True),
        _no_response,
    )

    assert response.status_code == 499


@pytest.mark.asyncio
async def test_no_response_error_is_not_hidden_for_connected_client() -> None:
    with pytest.raises(RuntimeError, match="No response returned"):
        await _call_next_allowing_client_disconnect(
            _Request(disconnected=False),
            _no_response,
        )
