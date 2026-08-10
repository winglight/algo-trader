from __future__ import annotations

import json

import pytest

from src.broker_runner.reconciliation_store import (
    BrokerReconciliationStoreError,
    RedisBrokerReconciliationStore,
    reconciliation_evidence,
)


def _snapshot() -> dict:
    return {
        "schemaVersion": "broker-reconciliation.v1",
        "executionTargetId": "okx-spot-demo-paper-1",
        "orderUpdates": [],
        "fills": [],
        "positions": [{"instrumentId": "crypto-spot:BTC-USDT:OKX"}],
        "balances": [{"currency": "USDT"}],
    }


def test_reconciliation_evidence_is_target_scoped_and_redacted() -> None:
    cursor_key, cursor, generation_key, generation = reconciliation_evidence(
        _snapshot(), generation=7
    )

    assert cursor_key == "broker:reconciliation:okx-spot-demo-paper-1:cursor"
    assert generation_key == "broker:reconciliation:okx-spot-demo-paper-1:generation"
    assert generation == "7"
    payload = json.loads(cursor)
    assert payload["generation"] == 7
    assert payload["counts"] == {
        "orderUpdates": 0,
        "fills": 0,
        "positions": 1,
        "balances": 1,
    }
    assert set(payload) == {
        "schemaVersion",
        "executionTargetId",
        "generation",
        "snapshotHash",
        "reconciledAtUtc",
        "counts",
    }


def test_reconciliation_evidence_rejects_missing_target_or_generation() -> None:
    with pytest.raises(BrokerReconciliationStoreError):
        reconciliation_evidence({}, generation=1)
    with pytest.raises(BrokerReconciliationStoreError):
        reconciliation_evidence(_snapshot(), generation=0)


@pytest.mark.asyncio
async def test_reconciliation_store_writes_generation_and_cursor_atomically() -> None:
    class Pipeline:
        def __init__(self) -> None:
            self.values = {}
            self.executed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        def set(self, key, value):
            self.values[key] = value
            return self

        async def execute(self):
            self.executed = True

    class Client:
        def __init__(self) -> None:
            self.transaction = None
            self.instance = Pipeline()

        def pipeline(self, *, transaction):
            self.transaction = transaction
            return self.instance

    class Manager:
        def __init__(self) -> None:
            self.client = Client()

        async def get_client(self):
            return self.client

    manager = Manager()
    store = RedisBrokerReconciliationStore(manager)  # type: ignore[arg-type]
    await store.record(_snapshot(), generation=3)

    assert manager.client.transaction is True
    assert manager.client.instance.executed is True
    assert manager.client.instance.values[
        "broker:reconciliation:okx-spot-demo-paper-1:generation"
    ] == "3"
    assert "broker:reconciliation:okx-spot-demo-paper-1:cursor" in (
        manager.client.instance.values
    )
