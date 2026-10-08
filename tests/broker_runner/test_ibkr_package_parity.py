from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from src.broker_adapters.ibkr_paper.adapter import (
    IBKRPaperAdapter as CoreIBKRPaperAdapter,
    _ib_datetime_payload as core_datetime_payload,
    _map_ib_order_result as core_map_order_result,
)
from ati_shared_sdk.common.broker.dto import dataclass_to_payload


PACKAGE_ROOT = (
    Path(__file__).parents[2]
    / "adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper"
)


def _load_external_adapter_module():
    package_init = PACKAGE_ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "algo_trader_broker_adapter_ibkr_paper",
        package_init,
        submodule_search_locations=[str(PACKAGE_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return sys.modules[f"{spec.name}.adapter"]


def test_external_capabilities_match_core_provider() -> None:
    external = _load_external_adapter_module()
    core_adapter = CoreIBKRPaperAdapter({}, client=object(), supervisor=object())
    package_adapter = external.IBKRPaperAdapter({}, client=object(), supervisor=object())

    assert dataclass_to_payload(package_adapter.capabilities()) == dataclass_to_payload(
        core_adapter.capabilities()
    )


def test_external_normalizers_match_core_provider() -> None:
    external = _load_external_adapter_module()
    result = type(
        "Result",
        (),
        {
            "status": "",
            "filled": 0.0,
            "remaining": 2.0,
            "rejection_reason": None,
            "order_id": 17,
            "perm_id": 91,
            "avg_fill_price": None,
            "contract": {"symbol": "MNQ"},
        },
    )()

    assert dataclass_to_payload(external._map_ib_order_result(result, open_close="O")) == (
        dataclass_to_payload(core_map_order_result(result, open_close="O"))
    )
    for value in ("20260715-13:45:00", "2026-07-15T13:45:00Z", None):
        assert external._ib_datetime_payload(value) == core_datetime_payload(value)


@pytest.mark.asyncio
async def test_native_ib_account_read_flow_projects_into_account(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from ati_shared_sdk.common.options.models import ExecutionTarget
    from ati_shared_sdk.common.options.order_events import native_order_reference
    from src.account.options_projection import RunnerAccountEvidence

    # Reuse the adapter's single native read walkthrough rather than maintain
    # another fabricated Account DTO or a second acceptance scenario matrix.
    path = PACKAGE_ROOT.parent.parent / "tests" / "test_options_reads.py"
    spec = importlib.util.spec_from_file_location("ib_options_read_walkthrough", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = ExecutionTarget(broker="IBKR", environment="PAPER", account_id="fixture-account",
                             profile_id="fixture-profile", expected_generation=1)

    async def project(state):
        client = SimpleNamespace(option_account_state=AsyncMock(return_value=state))
        observation = await RunnerAccountEvidence(client).option_account_observation(target)
        assert observation.execution_target == target
        assert observation.option_buying_power == "8000" and observation.bp_semantics == "AVAILABLE_FUNDS"
        assert observation.raw_broker_buying_power["BuyingPower"] == "32000"
        assert [p.signed_contracts for p in observation.positions] == [2, -2]
        assert [(p.cost_basis_cash, p.average_premium_per_unit) for p in observation.positions] == [("480", "2.4"), ("-180", "0.9")]
        assert all(p.cost_basis_unit == "CASH_TOTAL" for p in observation.positions)
        assert observation.open_order_refs == [native_order_reference(target, "IBKR_PERM_ID", "19001")]
        assert "IB_MANUAL_ORDER_VISIBILITY_UNVERIFIED" in observation.quality_reasons
        assert len(observation.cash_executions) == 1
        booked = observation.cash_executions[0]
        assert (booked.source, booked.execution_id, booked.broker_order_id, booked.price) == (
            "IB_ACCOUNT_EXECUTION", "0001.fixture.980.02", "IBKR_PERM_ID:20980", "19.5")
        assert len(observation.lifecycle_events) == 1
        lifecycle = observation.lifecycle_events[0]
        assert (lifecycle.source, lifecycle.kind, lifecycle.delivered_shares, lifecycle.cash_delta,
                lifecycle.effective_date, lifecycle.effective_at) == (
                    "IB_FLEX_EAE", "ASSIGNMENT", -100, "59500", "2026-10-07", None)

    async def project_snapshot(adapter, scope, contracts, bindings, snapshot):
        from dataclasses import asdict
        from datetime import datetime, timezone
        from algo_trader_broker_sdk.options import QualificationBatch, QualificationResult
        from ati_shared_sdk.common.options.market import OptionMarketQuery, OptionMarketEvidence
        from ati_shared_sdk.common.options.economics import portfolio_greeks
        from ati_shared_sdk.common.options.errors import OptionDomainError
        from src.market_data.options_service import OptionMarketService
        query = OptionMarketQuery(context=target, purpose="RESEARCH", feed="IBKR_LIVE", max_age_ms=5000,
            max_leg_skew_ms=1000,
            legs=[dict(leg_id=f"L{i}", contract=dict(contract_id=contract.canonical_id, **asdict(contract.key)),
                ratio=1 if i == 0 else -1) for i, contract in enumerate(contracts)],
            bindings=[dict(leg_id=f"L{i}", contract_id=binding.canonical_id, broker="IBKR", environment="PAPER",
                profile_id=target.profile_id, generation=1, provider_contract_id=binding.broker_contract_id,
                local_symbol=binding.local_symbol, exchange=binding.exchange, trading_class=None, min_tick="0.01",
                qualified_at=binding.qualified_at, metadata_hash="b" * 64) for i, binding in enumerate(bindings)])
        runner = SimpleNamespace(guard_option_context=AsyncMock(), option_capabilities=adapter.option_capabilities,
            qualify_option_contracts=AsyncMock(return_value=QualificationBatch(tuple(
                QualificationResult(contract.canonical_id, "EXACT", binding, contract, ())
                for contract, binding in zip(contracts, bindings)), snapshot.observed_at)),
            option_snapshot=AsyncMock(return_value=snapshot))
        market = await OptionMarketService(runner).snapshot(query)
        assert len(market.native_greeks) == 2 and not market.executable
        assert market.native_greeks[0] == dataclass_to_payload(snapshot.quotes[0].native_greeks)
        assert OptionMarketEvidence.model_validate(market.model_dump(mode="json")) == market
        with pytest.raises(OptionDomainError, match="GREEKS_MISSING"):
            portfolio_greeks(query.legs, {leg.leg_id: leg.ratio for leg in query.legs}, market.quotes,
                             now=datetime.now(timezone.utc))

    await module.read_flow(monkeypatch, scope=RunnerAccountEvidence.scope(target), consume_account=project,
                           consume_snapshot=project_snapshot)
