from __future__ import annotations

import asyncio
from types import SimpleNamespace

from algo_trader_broker_adapter_ibkr_paper.settings import IBGatewaySettings
from algo_trader_broker_adapter_ibkr_paper.client import IBAsyncClient


class _FakeEvent:
    def __init__(self) -> None:
        self.handlers: list[object] = []

    def __iadd__(self, handler):  # noqa: ANN001
        self.handlers.append(handler)
        return self


class _FakePnLIB:
    def __init__(self) -> None:
        self.pnlEvent = _FakeEvent()
        self.req_pnl_calls: list[tuple[str, str]] = []
        self.pnl = SimpleNamespace(
            account="DU123456",
            modelCode="",
            realizedPnL=325.12,
            unrealizedPnL=684.52,
        )

    def isConnected(self) -> bool:
        return True

    def managedAccounts(self) -> list[str]:
        return ["DU123456"]

    def reqPnL(self, account: str, modelCode: str = ""):  # noqa: N802
        self.req_pnl_calls.append((account, modelCode))
        return self.pnl


def test_get_account_pnl_reads_live_req_pnl_object_without_waiting_for_event() -> None:
    async def _run() -> None:
        fake_ib = _FakePnLIB()
        client = IBAsyncClient(IBGatewaySettings())
        client._ib = fake_ib  # type: ignore[assignment]
        client._connected.set()

        snapshot = await client.get_account_pnl("DU123456", timeout=0.01)

        assert fake_ib.req_pnl_calls == [("DU123456", "")]
        assert snapshot == {"RealizedPnL": 325.12, "UnrealizedPnL": 684.52}

    asyncio.run(_run())
