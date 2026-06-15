from __future__ import annotations

import asyncio

from src.common.orders import OrderSide
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord, OrderStatus, OrderType
from src.orders.service import OrderExecutionService, OrderSubmission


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
