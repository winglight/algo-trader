"""Real native lot projection, scoped Orders HTTP proof and Risk/EE queue."""

from types import SimpleNamespace
import pytest
from src.orders.models import OrderRecord, OrderType
from src.orders.service import OrderExecutionService
from src.risk_service.entry_references import restore
from src.risk_service.spec_runtime import build_spec_runtime_record
from src.risk_service.strategy_positions import contexts
from src.strategy_spec_service.screener_execution_protection import build
from ati_shared_sdk.common.screener_strategy import ScreenerStrategyContract
from tests.copilot_service.test_screener_contract import dedicated
from tests.risk_service.test_strategy_position_isolation import setup


@pytest.mark.asyncio
@pytest.mark.parametrize("price,reference", [(90, "stop"), (120, "target")])
async def test_screener_binding_protects_only_its_real_native_lots_without_a_deployment(
    price, reference
):
    service, base, repo, client, _, _ = await setup()
    binding_id = "binding-" + "a" * 32
    binding = {"binding_id": binding_id, "package_id": 7, "version_id": 9}
    value = build(binding, ScreenerStrategyContract.model_validate(dedicated()), "MNQ")
    # The fixture isolates native stop/target admission from the independently
    # covered production equity-session calendar. No market or broker I/O.
    value["riskManagementSpec"] = {}
    record = build_spec_runtime_record(value)
    service._spec_runtime_registry.replace_for_symbol("MNQ", [record])
    opening = repo.rows[0]
    for row in repo.rows:
        row["sec_type"] = "STK"
    await service._state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 3,
                    "avg_cost": 500 / 3,
                    "account": "DU1",
                    "local_symbol": "MNQZ6",
                    "contract_id": 815824267,
                    "sec_type": "STK",
                }
            ]
        }
    )
    opening.update(
        metrics_owner_id="screener-binding:" + binding_id,
        deployment_id=None,
        package_id=7,
        package_version_id=9,
        strategy="screener:" + binding_id,
        strategy_name="ORB15",
        workflow_id=record.workflow_id,
        spec_hash=record.spec_hash,
    )
    opening["raw_payload"]["metadata"] = {
        "entrySignal": {"referenceLevels": {"screenerStop": 90, "screenerTarget": 120}}
    }
    try:
        owned = await contexts(service, base)
        assert len(owned) == 1 and owned[0].quantity == 1
        await restore(service, record, owned[0])
        base.market_price = price
        await service.evaluate_position(base)
        await service.evaluate_position(base)
        exits = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert len(exits) == 1
        order = exits[0]
        assert order.quantity == 1 and order.deployment_id is None
        assert order.metrics_owner_id == "screener-binding:" + binding_id
        assert order.strategy == "screener:" + binding_id
        assert order.raw_payload["metadata"]["strategy_position_scope"]["entryLinks"] == [
            {"order_id": "1", "quantity": "1"}
        ]
        from src.risk_service.spec_exit_scope import expected_scope

        scope = expected_scope(record, owned[0])
        assert OrderExecutionService.spec_exit_record_matches_scope(
            OrderRecord.from_row(opening), scope
        )
        assert not OrderExecutionService.spec_exit_record_matches_scope(
            OrderRecord.from_row(opening),
            {**scope, "expected_metrics_owner_id": "screener-binding:binding-" + "b" * 32},
        )
        assert not OrderExecutionService.spec_exit_record_matches_scope(
            OrderRecord.from_row(opening), {**scope, "expected_spec_hash": "foreign"}
        )
        assert reference in order.rule_id
    finally:
        await client.aclose()


def test_screener_standalone_identity_requires_exact_binding_and_strategy_pair():
    from src.native_strategy_owners import standalone_strategy_matches, screener_binding_owner

    owner = "screener-binding:binding-" + "a" * 32
    assert standalone_strategy_matches(owner, "screener:binding-" + "a" * 32)
    assert not standalone_strategy_matches(owner, "copilot")
    assert not standalone_strategy_matches(owner, "screener:binding-" + "b" * 32)
    assert not screener_binding_owner("screener-binding:anything")
