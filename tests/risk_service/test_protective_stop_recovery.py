from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.common.risk.engine import PositionRiskContext
from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient
from src.risk_service.service import RiskService


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary_incomplete", [False, True])
async def test_option_journal_backlog_cannot_block_stock_exit_handoff(ordinary_incomplete):
    service = RiskService()
    record = SimpleNamespace(metadata={"deploymentId": 43}, strategy_id="strategy43",
                             workflow_id="wf", spec_hash="hash")
    context = PositionRiskContext(symbol="QQQ", account="synthetic", quantity=-40,
        avg_cost=655.45, contract_id=320227571, local_symbol="QQQ",
        position_opened_at=datetime(2026, 11, 17, 15, 35, 20, tzinfo=timezone.utc))
    queried = []

    def respond(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/orders", "Option journal orders must never be cancelled"
        excluded = request.url.params.get("exclude_options") == "true"
        queried.append(excluded)
        # The production symptom is 318 unrelated pending option journal rows;
        # the actual ordinary account has no active closing/protective order.
        if excluded and not ordinary_incomplete:
            return httpx.Response(200, json={"items": [], "total": 0})
        rows = [{"id": i, "order_type": "LMT", "side": "SELL",
                 "order_source": "options" if not excluded else "risk"} for i in range(100)]
        return httpx.Response(200, json={"items": rows, "total": 318})

    client = AsyncOrdersClient("http://orders", transport=httpx.MockTransport(respond))
    service._orders_client = client
    try:
        released, predecessor = await service._cancel_tracked_protective_stop(
            record=record, context=context, reason="spec_ee_exit_position")
        assert released is (not ordinary_incomplete)
        assert predecessor is None
        assert queried == [True]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_native_adoption_uses_actual_orders_client_contract():
    service = RiskService.__new__(RiskService)
    service._append_exit_log = lambda **_kwargs: None
    record = SimpleNamespace(metadata={'deploymentId': 6}, strategy_id='strategy6',
                             workflow_id='wf', spec_hash='hash')
    context = PositionRiskContext(symbol='MNQ', account='native-account', quantity=-1, avg_cost=28182.75,
        contract_id=123, local_symbol='MNQZ6', position_opened_at=datetime(2026, 11, 4, tzinfo=timezone.utc))
    child = {'id': 631, 'source': 'native_future_protection', 'sec_type': 'FUT',
        'metrics_owner_id': 'spec-deployment:6', 'contract_fingerprint': 'conid:123',
        'side': 'BUY', 'quantity': 1, 'adapter_order_id': '180916',
        'parent_order_id': '630', 'stop_price': 28290.75, 'order_type': 'STP',
        'position_effect': 'CLOSE'}
    def respond(request):
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        if request.url.path == '/orders':
            return httpx.Response(200, json={'items': [{'id': 631, 'order_type': 'STP', 'side': 'BUY'}]})
        assert request.headers.get('X-Spec-Exit-Scope')
        value = child if request.url.path.endswith('/631') else {
            'id': 630, 'metrics_owner_id': 'spec-deployment:6', 'executed_at': context.position_opened_at.isoformat()}
        return httpx.Response(200, json={'order': value, 'scopeVerified': 'spec-exit.v1'})
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(respond))
    service._orders_client = client
    try:
        adopted = await RiskService._find_legacy_spec_stop(service, record, context, datetime.now(timezone.utc))
        assert adopted.order_id == 631 and adopted.stop_price == 28290.75
    finally:
        await client.aclose()
