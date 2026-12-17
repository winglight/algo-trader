import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ati_shared_sdk.common.broker import OrderResult
from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.orders import OrderSide, OrderSource, OrderStatus, OrderType
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission


@pytest.mark.parametrize("asset", ["STK", "FUT", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"])
@pytest.mark.parametrize("source", [OrderSource.MANUAL, OrderSource.STRATEGY, OrderSource.RISK, OrderSource.SYSTEM])
@pytest.mark.parametrize("allowed", [False, True, "unknown"])
def test_every_submission_source_and_asset_crosses_admission_after_legacy_risk_and_before_send(asset, source, allowed):
    async def scenario():
        events = []
        crypto = asset.startswith("CRYPTO")
        pending = OrderRecord(id=71, adapter_id="ccxt_crypto" if crypto else "ibkr_paper", symbol="BTC/USDT" if crypto else "MNQ" if asset == "FUT" else "SPY",
            order_source=source, status=OrderStatus.PENDING_SUBMIT, order_type=OrderType.LIMIT)
        repository = SimpleNamespace(get_by_command_id=AsyncMock(return_value=None), update_fields=AsyncMock(return_value=pending))
        async def admit(order, submission, send, **kwargs):
            assert order is pending and submission.order_source == source and not kwargs
            assert events == ["risk", "persist"]
            events.append("admission")
            if not allowed: raise OptionDomainError("ACCOUNT_BP_EXCEEDED", "Insufficient buying power")
            result = await send()
            if allowed == "unknown":
                raise OptionDomainError("EXPOSURE_DISPATCH_UNRESOLVED", "Requires reconciliation", status=503)
            return result
        admission = SimpleNamespace(dispatch=AsyncMock(side_effect=admit),
            repository=SimpleNamespace(has_order=AsyncMock(return_value=False)))
        service = OrderExecutionService(repository, OrdersServiceSettings(), exposure_admission=admission)
        async def risk(submission, **kwargs): events.append("risk")
        async def persist(*args): events.append("persist"); return pending
        async def send(**kwargs):
            events.append("broker")
            return SimpleNamespace(adapter_metadata={'extensions':{'brokerOrderUpdateV2':{
                'identity':{'executionTargetId':'native-source-fact'}}}})
        service._broker_manifest_cache = {"capabilities": {"asset_classes": ["STK", "FUT", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"], "order_types": ["MKT", "LMT", "STP", "STP LMT"], "time_in_force": ["DAY", "GTC"]}}
        service._active_adapter_identity = AsyncMock(return_value=(pending.adapter_id, "PAPER"))
        service._enforce_global_risk_gate = risk
        service._create_pending_record = persist
        service._apply_execution_preferences = AsyncMock()
        service._validate_crypto_spot_submission = MagicMock()
        service._validate_crypto_perpetual_submission = MagicMock()
        service._crypto_neutral_fields = MagicMock(return_value={})
        service._submit_to_ib = AsyncMock(side_effect=send)
        service._submit_crypto_spot_order = AsyncMock(side_effect=send)
        service._submit_crypto_perpetual_order = AsyncMock(side_effect=send)
        service._finalise_submission = AsyncMock(return_value=pending)
        service._mark_submission_failed = AsyncMock()
        service._maybe_schedule_market_timeout = MagicMock()
        submission = OrderSubmission(symbol=pending.symbol, sec_type=asset, side=OrderSide.BUY, quantity=1,
            order_type=OrderType.LIMIT, limit_price=20, tif="GTC" if crypto else "DAY", order_source=source)
        if allowed == "unknown":
            with pytest.raises(OrderExecutionError, match="EXPOSURE_DISPATCH_UNRESOLVED"):
                await service.submit_order(submission)
            assert events == ["risk", "persist", "admission", "broker"]
            service._mark_submission_failed.assert_not_awaited()
            service._finalise_submission.assert_not_awaited()
        elif allowed:
            assert await service.submit_order(submission) is pending
            assert events == ["risk", "persist", "admission", "broker"]
            expected = service._submit_crypto_spot_order if asset == "CRYPTO_SPOT" else service._submit_crypto_perpetual_order if asset == "CRYPTO_PERPETUAL" else service._submit_to_ib
            expected.assert_awaited_once()
        else:
            with pytest.raises(OrderExecutionError, match="ACCOUNT_BP_EXCEEDED"):
                await service.submit_order(submission)
            assert events == ["risk", "persist", "admission"]
            assert not service._inflight_submission_ids
            service._mark_submission_failed.assert_awaited_once()
            service._submit_to_ib.assert_not_awaited()
            service._submit_crypto_spot_order.assert_not_awaited()
            service._submit_crypto_perpetual_order.assert_not_awaited()
        admission.dispatch.assert_awaited_once()
    asyncio.run(scenario())



@pytest.mark.parametrize("sec_type,payload,currency", [("STK", None, "USD"), ("FUT", None, "USD"),
    ("STK", {"currency": "cad"}, "CAD"), ("FUT", {"metadata": {"currency": "eur"}}, "EUR")])
def test_stop_modification_cannot_bypass_admission(sec_type, payload, currency):
    async def scenario():
        order = OrderRecord(id=19, adapter_id="ibkr_paper", adapter_order_id="native-stop", symbol="SPY", sec_type=sec_type, raw_payload=payload,
            side=OrderSide.SELL, quantity=1., order_type=OrderType.STOP, status=OrderStatus.SUBMITTED, order_source=OrderSource.MANUAL)
        repository = SimpleNamespace(get_by_identifiers=AsyncMock(return_value=order))
        async def reject(current, submission, send, *, modification):
            assert current is order and modification and submission.stop_price == 20.
            assert submission.currency == currency
            raise OptionDomainError("EXPOSURE_MODIFICATION_REQUIRES_RECONCILIATION", "Needs adjusted admission")
        admission = SimpleNamespace(dispatch=AsyncMock(side_effect=reject))
        service = OrderExecutionService(repository, OrdersServiceSettings(), exposure_admission=admission)
        service._submit_to_ib = AsyncMock()
        with pytest.raises(OrderExecutionError, match="EXPOSURE_MODIFICATION_REQUIRES_RECONCILIATION"):
            await service.modify_stop_order(id=order.id, stop_price=20.)
        admission.dispatch.assert_awaited_once()
        service._submit_to_ib.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_managed_future_stop_only_requests_eth_when_created():
    order = OrderRecord(
        id=19, adapter_id="ibkr_paper", adapter_order_id="89", adapter_order_ref="42",
        symbol="MNQ", sec_type="FUT", account="DU1", side=OrderSide.BUY, quantity=1,
        order_type=OrderType.STOP, status=OrderStatus.PRESUBMITTED, stop_price=105,
        contract_fingerprint="conid:11", position_effect="CLOSE", client_order_id="stp-order",
        raw_payload={"metadata": {"managed_broker_stop": True}},
    )
    update = SimpleNamespace(
        adapter_id="ibkr_paper", adapter_order_id="89", adapter_order_ref="42", status="PreSubmitted",
        filled=0, message={"order": {"account": "DU1", "action": "BUY", "orderType": "STP",
            "auxPrice": 105, "totalQuantity": 1, "outsideRth": True}, "contract": {"conId": 11}},
    )
    broker = SimpleNamespace(
        place_future_order=AsyncMock(return_value=OrderResult(
            adapter_id="ibkr_paper", adapter_order_id="89", status="PreSubmitted",
            filled=0, remaining=1, avg_fill_price=None, contract={"conId": 11},
        )),
        request_open_orders=AsyncMock(return_value=[update]),
    )
    repository = SimpleNamespace(get_by_identifiers=AsyncMock(return_value=order))
    service = OrderExecutionService(repository, OrdersServiceSettings())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    service._admit_close_submission = AsyncMock()
    service._finalise_submission = AsyncMock(return_value=order)

    await service.modify_stop_order(id=19, stop_price=105)

    request = broker.place_future_order.await_args.args[0]
    assert request.adapter_order_id == "89"
    assert "outsideRth" not in request.adapter_parameters

    submission = OrderSubmission(
        symbol="MNQ", side=OrderSide.BUY, quantity=1, order_type=OrderType.STOP,
        sec_type="FUT", stop_price=105, account="DU1", position_effect="CLOSE",
        contract_fingerprint="conid:11", reduce_only=True, outside_rth=True,
        raw_payload={"metadata": {"managed_broker_stop": True, "outside_rth": True}},
    )
    await service._submit_to_ib(submission=submission, sec_type="FUT", exchange="CME", currency="USD", tif="GTC")
    request = broker.place_future_order.await_args.args[0]
    assert request.adapter_order_id is None
    assert request.adapter_parameters["outsideRth"] is True


@pytest.mark.asyncio
async def test_managed_future_stop_exposes_native_guard_rejection():
    order = OrderRecord(
        id=19, adapter_id="ibkr_paper", adapter_order_id="89", symbol="MNQ", sec_type="FUT",
        account="DU1", side=OrderSide.BUY, quantity=1, order_type=OrderType.STOP,
        status=OrderStatus.SUBMITTED, position_effect="CLOSE", contract_fingerprint="conid:11",
        raw_payload={"metadata": {"managed_broker_stop": True}},
    )
    repository = SimpleNamespace(get_by_identifiers=AsyncMock(return_value=order))
    service = OrderExecutionService(repository, OrdersServiceSettings())
    service._admit_close_submission = AsyncMock()
    service._submit_to_ib = AsyncMock(side_effect=BrokerError(
        "The exact native futures position is required.", code="FUTURE_REDUCTION_UNCONFIRMED",
    ))
    service._finalise_submission = AsyncMock()

    with pytest.raises(OrderExecutionError, match="FUTURE_REDUCTION_UNCONFIRMED: The exact native futures position is required"):
        await service.modify_stop_order(id=19, stop_price=104)

    service._finalise_submission.assert_not_awaited()
