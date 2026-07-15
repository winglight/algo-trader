from __future__ import annotations

import pytest

from src.broker_runner.active_selection import RedisActiveAdapterSelectionStore
from src.broker_runner.profile_models import AdapterProfileError


class _Client:
    def __init__(self, value=None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error

    async def get(self, _key):
        if self.error is not None:
            raise self.error
        return self.value


class _Manager:
    def __init__(self, client: _Client) -> None:
        self.client = client

    async def get_client(self):
        return self.client


@pytest.mark.asyncio
async def test_missing_selection_is_distinct_from_empty_selection() -> None:
    missing = RedisActiveAdapterSelectionStore(_Manager(_Client(None)), "active")
    empty = RedisActiveAdapterSelectionStore(_Manager(_Client(b"  ")), "active")

    assert await missing.read_active_profile_id() is None
    with pytest.raises(AdapterProfileError) as exc_info:
        await empty.read_active_profile_id()
    assert exc_info.value.code == "broker_active_selection_invalid"


@pytest.mark.asyncio
async def test_selection_store_failure_does_not_return_default() -> None:
    store = RedisActiveAdapterSelectionStore(
        _Manager(_Client(error=RuntimeError("redis down"))),
        "active",
    )

    with pytest.raises(AdapterProfileError) as exc_info:
        await store.read_active_profile_id()

    assert exc_info.value.code == "broker_active_selection_unavailable"


@pytest.mark.asyncio
async def test_selection_decodes_profile_id_without_writing() -> None:
    store = RedisActiveAdapterSelectionStore(
        _Manager(_Client(b"ibkr_paper")),
        "active",
    )

    assert await store.read_active_profile_id() == "ibkr_paper"
