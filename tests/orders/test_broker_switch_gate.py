from __future__ import annotations

import pytest

from ati_shared_sdk.common.broker_switch import BrokerSwitchGateError
from src.orders.config import OrdersServiceSettings
from src.orders.service import OrderExecutionService


class _BlockingGate:
    async def ensure_side_effect_allowed(self) -> None:
        raise BrokerSwitchGateError(
            "broker_adapter_switch_in_progress",
            "Broker adapter switch is in progress",
            operation_id="op-gate",
            correlation_id="corr-gate",
        )


@pytest.mark.asyncio
async def test_orders_submission_gate_blocks_before_broker_side_effect() -> None:
    service = OrderExecutionService(
        repository=object(),  # type: ignore[arg-type]
        settings=OrdersServiceSettings(),
        broker_switch_gate_reader=_BlockingGate(),  # type: ignore[arg-type]
    )

    with pytest.raises(BrokerSwitchGateError) as exc_info:
        await service._ensure_broker_switch_allows_submission()  # noqa: SLF001

    assert exc_info.value.operation_id == "op-gate"
