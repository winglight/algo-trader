from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission
from ati_shared_sdk.common.broker import BrokerOrderError, FutureOrderRequest, OrderResult


class _Repository:
    def __init__(self, existing: OrderRecord) -> None:
        self.existing = existing
        self.lookup_count = 0

    async def get_by_command_id(self, command_id: str) -> OrderRecord | None:
        self.lookup_count += 1
        if command_id == self.existing.command_id:
            return self.existing
        return None


class _OpenOrdersRepository:
    def __init__(self, orders: list[OrderRecord]) -> None:
        self.orders = orders

    async def list_open_orders(self) -> list[OrderRecord]:
        return list(self.orders)


def test_submit_order_returns_existing_record_for_duplicate_command_id() -> None:
    existing = OrderRecord(
        adapter_id="ibkr_paper",
        id=77,
        command_id="req-duplicate-1",
        symbol="MNQ",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        status=OrderStatus.SUBMITTED,
    )
    repository = _Repository(existing)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: (_ for _ in ()).throw(AssertionError("broker should not be called")),
    )

    submission = OrderSubmission(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=24640,
        sec_type="FUT",
        command_id="req-duplicate-1",
    )

    result = asyncio.run(service.submit_order(submission))

    assert result is existing
    assert repository.lookup_count == 1


def test_find_pending_exit_order_filters_by_contract_metadata() -> None:
    other_contract = OrderRecord(
        adapter_id="ibkr_paper",
        id=10,
        symbol="MNQ",
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        raw_payload={
            "contract_id": 3003,
            "local_symbol": "MNQM6",
            "metadata": {"execution_kind": "exit"},
        },
    )
    matching_contract = OrderRecord(
        adapter_id="ibkr_paper",
        id=11,
        symbol="MNQ",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
        raw_payload={
            "metadata": {
                "execution_kind": "exit",
                "contract_id": 4004,
                "local_symbol": "MNQU6",
            }
        },
    )
    service = OrderExecutionService(
        repository=_OpenOrdersRepository([other_contract, matching_contract]),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )

    pending = asyncio.run(
        service._find_pending_exit_order(
            symbol="MNQ",
            contract_id=4004,
            local_symbol="MNQU6",
        )
    )

    assert pending is matching_contract


def test_submit_order_slots_payload_validation_does_not_require_dict() -> None:
    existing = OrderRecord(
        adapter_id="ibkr_paper",
        id=88,
        command_id="req-duplicate-slots",
        symbol="MES",
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
    )
    repository = _Repository(existing)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: (_ for _ in ()).throw(AssertionError("broker should not be called")),
    )

    submission = OrderSubmission(
        symbol="MESH6",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.MARKET,
        sec_type="FUT",
        command_id="req-duplicate-slots",
    )

    result = asyncio.run(service.submit_order(submission))

    assert result is existing
    assert submission.symbol == "MES"
    assert submission.local_symbol == "MESH6"


def test_normalise_exchange_uses_index_future_default_venue() -> None:
    existing = OrderRecord(
        adapter_id="ibkr_paper",
        id=99,
        command_id="req-exchange-1",
        symbol="YM",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        status=OrderStatus.SUBMITTED,
    )
    repository = _Repository(existing)
    service = OrderExecutionService(
        repository=repository,  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        ib_client_factory=lambda: (_ for _ in ()).throw(AssertionError("broker should not be called")),
    )

    assert service._normalise_exchange("YM", "FUT", None) == "CBOT"
    assert service._normalise_exchange("YM", "FUT", "SMART") == "CBOT"
    assert service._normalise_exchange("MES", "FUT", "SMART") == "CME"


@pytest.mark.asyncio
async def test_submit_order_allows_index_future_root_without_explicit_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SubmitRepository:
        async def get_by_command_id(self, _command_id: str) -> OrderRecord | None:
            return None

    service = OrderExecutionService(
        repository=_SubmitRepository(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
    )
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper", "environment": "PAPER",
        "capabilities": {"asset_classes": ["STK","FUT"],"order_types": ["MKT","LMT","STP","STP LMT"],"time_in_force": ["DAY","GTC"]}}
    pending = OrderRecord(
        adapter_id="ibkr_paper",
        id=101,
        command_id="req-index-future-root",
        symbol="MNQ",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        status=OrderStatus.PENDING_SUBMIT,
    )
    captured: dict[str, object] = {}

    async def fake_enforce_global_risk_gate(_submission: OrderSubmission) -> None:
        return None

    async def fake_create_pending_record(*_args: object, **_kwargs: object) -> OrderRecord:
        return pending

    async def fake_submit_to_ib(
        *,
        submission: OrderSubmission,
        sec_type: str,
        exchange: str,
        currency: str,
        tif: str,
        adapter_order_id: str | None = None,
    ) -> OrderResult:
        captured["request"] = FutureOrderRequest(
            symbol=submission.symbol,
            side=submission.side.value,
            quantity=submission.quantity,
            order_type=submission.order_type.value,
            exchange=exchange,
            currency=currency,
            local_symbol=submission.local_symbol,
            last_trade_date=submission.last_trade_date or "",
            contract_id=service._contract_id_from_submission(submission),
            tif=tif,
            adapter_order_id=adapter_order_id,
        )
        return OrderResult(
            adapter_id="ibkr_paper",
            adapter_order_id="7001",
            status="Submitted",
            filled=0,
            remaining=1,
            avg_fill_price=None,
            contract={},
            adapter_metadata={"schemaVersion": 1, "native": {}, "diagnostics": {}, "extensions": {}},
        )

    async def fake_finalise_submission(
        order: OrderRecord,
        *_args: object,
        **_kwargs: object,
    ) -> OrderRecord:
        return order

    monkeypatch.setattr(service, "_enforce_global_risk_gate", fake_enforce_global_risk_gate)
    monkeypatch.setattr(service, "_create_pending_record", fake_create_pending_record)
    monkeypatch.setattr(service, "_submit_to_ib", fake_submit_to_ib)
    monkeypatch.setattr(service, "_finalise_submission", fake_finalise_submission)

    result = await service.submit_order(
        OrderSubmission(
            symbol="MNQ",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            sec_type="FUT",
            exchange="CME",
            command_id="req-index-future-root",
        )
    )

    request = captured["request"]
    assert result is pending
    assert isinstance(request, FutureOrderRequest)
    assert request.symbol == "MNQ"
    assert request.local_symbol is None
    assert request.last_trade_date == ""
    assert request.contract_id is None
    service._cancel_market_timeout(pending.id)
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize('metadata', [None, {}, {'environment':'LIVE'},
    {'adapter_id':'retired','environment':'PAPER','capabilities':{'asset_classes':['STK'],'requires_explicit_asset_class':True}}])
@pytest.mark.parametrize('asset,symbol',[('FUT','MNQ'),(None,'AAPL')])
async def test_native_metadata_never_prevents_persistence_or_runner_dispatch(monkeypatch,metadata,asset,symbol):
    from types import SimpleNamespace as N
    from unittest.mock import AsyncMock
    pending=OrderRecord(id=91,adapter_id='ledger-source',symbol=symbol,status=OrderStatus.SUBMITTED)
    repo=N(get_by_command_id=AsyncMock(return_value=None))
    client=N(get_manifest=AsyncMock(side_effect=ConnectionError('No native metadata')))
    service=OrderExecutionService(repository=repo,settings=OrdersServiceSettings(),ib_client_factory=lambda:client)
    service._broker_manifest_cache=metadata
    monkeypatch.setattr(service,'_enforce_global_risk_gate',AsyncMock())
    monkeypatch.setattr(service,'_create_pending_record',AsyncMock(return_value=pending))
    monkeypatch.setattr(service,'_submit_to_ib',AsyncMock(return_value=OrderResult(adapter_id='native',adapter_order_id='1',status='Submitted',filled=0,remaining=1,avg_fill_price=None,contract={})))
    monkeypatch.setattr(service,'_finalise_submission',AsyncMock(return_value=pending))
    result=await service.submit_order(OrderSubmission(symbol=symbol,side=OrderSide.BUY,quantity=1,
        order_type=OrderType.LIMIT,limit_price=100,sec_type=asset,command_id='business-command'))
    assert result is pending
    service._create_pending_record.assert_awaited_once()
    service._submit_to_ib.assert_awaited_once()
    service._cancel_market_timeout(pending.id)
    await asyncio.sleep(0)
