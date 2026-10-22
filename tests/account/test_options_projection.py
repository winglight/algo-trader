import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload as payload
from ati_shared_sdk.common.broker.options import (
    BrokerOptionBinding, NativeBuyingPower, NativeOrderReference, OptionAccountPermissions, OptionAccountPosition,
    OptionAccountState, NativeStockInventory, NativeStockPosition, OptionContract, OptionContractKey, OptionLifecycleEvent, option_from_payload,
)
from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, OwnedLotEvidence, reconcile_account
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import native_order_reference
from src.account.options_projection import RunnerAccountEvidence

TIME = "2026-10-05T14:00:00Z"
TARGET = ExecutionTarget(account_id="a", broker="IBKR", environment="PAPER", profile_id="p", expected_generation=7)


@pytest.fixture
def state():
    scope = RunnerAccountEvidence.scope(TARGET)
    key = OptionContractKey("SPY", "2026-10-09", "C", "600", "USD", 100, "AMERICAN", "PHYSICAL", "STANDARD_100_SHARES")
    contract = OptionContract("opt_" + digest(payload(key)), key, None, None, None, "ACTIVE")
    binding = BrokerOptionBinding("ibkr_paper", "fixture", "paper", "a", contract.canonical_id,
        "conid-fixture", "SPY-fixture", "SMART", TIME, "catalog-fixture")
    position = OptionAccountPosition(contract, binding, "position-fixture", 2, "240", "CASH_PER_CONTRACT",
        "raw-position", "f" * 64, TIME, TIME)
    return OptionAccountState(scope, "snapshot-fixture", TIME, TIME, "USD", "10000.123456789012", "9000", "8000",
        (NativeBuyingPower("AvailableFunds", "8000"), NativeBuyingPower("BuyingPower", "20000")), "AVAILABLE_FUNDS",
        "source-checkpoint", (position,), (), (NativeOrderReference("ib-session", "open-order"),), (), True, True, True, True, ())


def projected(state):
    remote = SimpleNamespace(option_account_state=AsyncMock(return_value=state), option_recovery_context=AsyncMock(return_value=None))
    observation = asyncio.run(RunnerAccountEvidence(remote).option_account_observation(TARGET))
    remote.option_account_state.assert_awaited_once_with(state.scope)
    return observation


def test_exact_unit_conversion_and_native_buying_power_are_preserved(state):
    assert option_from_payload(OptionAccountState, payload(state)) == state
    observation = projected(state)
    assert observation.equity_cash == "10000.123456789012"
    assert observation.raw_broker_buying_power == {"AvailableFunds": "8000", "BuyingPower": "20000"}
    assert observation.option_buying_power == "8000"  # Never sum native fields.
    position = observation.positions[0]
    assert (position.cost_basis_cash, position.average_premium_per_unit) == ("480", "2.4")
    assert position.raw_cost_ref == "raw-position"
    assert position.contract.contract_id == state.positions[0].contract.canonical_id
    assert observation.stock_inventory is None and 'stock_inventory' not in payload(state)
    empty = NativeStockInventory('IB_POSITION_MULTI',(),True,(),TIME,TIME,'e'*64,provider_id=TARGET.broker)
    assert projected(replace(state,stock_inventory=empty)).stock_inventory.positions == []


@pytest.mark.parametrize("quantity,raw,unit,total,average", [
    (-3, "1.2", "PREMIUM_PER_UNIT", "-360", "1.2"),
    (3, "1", "CASH_TOTAL", "1", None),
    (2, "80.123456789012", "CASH_PER_CONTRACT", "160.246913578024", None),
    (2, "240", "UNKNOWN", None, None),
    (2, None, "CASH_PER_CONTRACT", None, None),
])
def test_costs_are_not_rounded_or_inferred(state, quantity, raw, unit, total, average):
    position = replace(state.positions[0], signed_contracts=quantity, raw_cost_value=raw, raw_cost_unit=unit)
    result = projected(replace(state, positions=(position,))).positions[0]
    assert (result.cost_basis_cash, result.average_premium_per_unit) == (total, average)
    assert result.cost_basis_unit == ("CASH_TOTAL" if total is not None else "UNKNOWN")


def test_adjusted_contract_retains_external_quantity_and_original_raw_hash(state):
    old = state.positions[0]
    key = replace(old.contract.key, deliverable_id="ADJUSTED_DELIVERY", multiplier=50)
    contract = replace(old.contract, key=key, canonical_id="opt_" + digest(payload(key)))
    position = replace(old, contract=contract, binding=replace(old.binding, canonical_id=contract.canonical_id))
    observation = projected(replace(state, positions=(position,)))
    assert not observation.positions
    retained = observation.unresolved_positions[0]
    assert retained.signed_quantity == "2" and retained.raw_payload_hash == old.raw_payload_hash
    assert retained.raw_ref == old.raw_ref and retained.provider_contract_id == old.binding.broker_contract_id


def test_unowned_open_orders_require_explicit_orders_evidence(state):
    observation = projected(state)
    ownership = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint="ownership", as_of=TIME, complete=True,
        lots=[OwnedLotEvidence(lot_id="lot", basket_id="basket", round_id="round", contract_id=state.positions[0].contract.canonical_id,
            signed_remaining_contracts=2, source_ref="fill")], allocated_lifecycle_refs=[], unresolved_order_refs=[])
    blocked = reconcile_account(observation, ownership)
    reference = native_order_reference(TARGET, "ib-session", "open-order")
    assert blocked.unowned_order_refs == [reference] and "UNOWNED_ORDERS" in blocked.blocking_reasons
    owned = OrdersOwnershipEvidence.model_validate({**ownership.model_dump(mode="json"), "owned_order_refs": [reference]})
    assert reconcile_account(observation, owned).complete
    assert not reconcile_account(projected(replace(state, orders_complete=False)), owned).complete


def test_lifecycle_correction_lineage_and_delivered_cash_survive_transport(state):
    event = OptionLifecycleEvent("assignment", "ASSIGNMENT", state.positions[0].contract.canonical_id, -1,
        "SPY", 100, "-60000", "USD", TIME, TIME, "ib-activities", 2, 1, "raw-activity")
    stock = NativeStockPosition('IBKR:100','SPY','100.125','USD','e'*64,TIME,TIME)
    state = replace(state, activities=(event,),stock_inventory=NativeStockInventory('IB_POSITION_MULTI',(stock,),True,(),TIME,TIME,'f'*64,provider_id=TARGET.broker))
    assert option_from_payload(OptionAccountState, payload(state)) == state
    converted = projected(state).lifecycle_events[0]
    assert converted.correction_of_revision == 1 and converted.revision == 2
    assert converted.cash_delta == "-60000" and converted.delivered_shares == 100
    assert converted.raw_ref == "raw-activity"
    assert projected(state).stock_inventory.positions[0].signed_quantity == '100.125'


@pytest.mark.parametrize("field,value", [("equity_cash", 100.1), ("option_buying_power", "1.2345678901234"),
    ("unknown_field", "ignored"), ("positions_complete", 1), ("bp_semantics", "GUESSED")])
def test_account_wire_is_closed_and_never_accepts_float_money(state, field, value):
    body = payload(state)
    body[field] = value
    with pytest.raises(BrokerContractError):
        option_from_payload(OptionAccountState, body)


def test_unknown_bp_duplicate_fields_and_scope_substitution_fail_closed(state):
    for overrides in [dict(bp_semantics="UNKNOWN"), dict(raw_buying_power=state.raw_buying_power * 2),
                      dict(scope=replace(state.scope, account="another-account"))]:
        with pytest.raises(BrokerContractError):
            replace(state, **overrides)
    with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
        projected(replace(state, scope=replace(state.scope, expected_generation=8)))


def test_permissions_distinguish_unknown_and_denied_and_do_not_invent_support():
    scope = RunnerAccountEvidence.scope(TARGET)
    permissions = OptionAccountPermissions(scope, "UNKNOWN", None, (), "DENIED", "UNKNOWN", "UNSUPPORTED", "UNKNOWN",
        TIME, "2026-10-05T14:00:05Z", "account-source", (), approval_authority="ORDER_VALIDATION")
    remote = SimpleNamespace(option_account_permissions=AsyncMock(return_value=permissions), guard_option_context=AsyncMock())
    async def scenario():
        collector = RunnerAccountEvidence(remote)
        await collector.guard_target(TARGET)
        return await collector.option_account_capabilities(TARGET)
    result = asyncio.run(scenario())
    assert result.approval_status == "UNKNOWN" and result.trading_entitlement == "DENIED"
    assert result.lifecycle_support == "UNSUPPORTED" and result.permitted_structures == []
    assert result.broker_decides_approval and result.permits_structure('LONG_CALL')
    assert not result.trading_permission_available
    with pytest.raises(BrokerContractError):
        replace(permissions, permitted_structures=("LONG_CALL",))


def test_account_application_wires_collector_only_with_explicit_account_credential(monkeypatch):
    from src.account import application
    from src.account.resources import AccountServiceResources
    from src.account.config import AccountServiceSettings
    token = "a" * 32
    calls = []
    remote = SimpleNamespace(close=AsyncMock())
    def factory(env, redis, *, options_service_token=None):
        calls.append(options_service_token)
        return lambda: remote
    monkeypatch.setattr(application, "_build_broker_runner_client_factory", factory)
    monkeypatch.setattr(application, "ensure_account_env_loaded", lambda: None)
    monkeypatch.setenv("ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER", "false")
    resources = AccountServiceResources(options_service_tokens={"account": token, "options": "o" * 32}, ib_client_factory=lambda: remote)
    app = application.create_app(AccountServiceSettings(service_registry_enabled=False), resources)
    assert isinstance(app.state.resources.option_broker_evidence, RunnerAccountEvidence)
    assert app.state.resources.option_broker_evidence.client is remote
    assert calls == [token]
    # Factory setup does not read any broker endpoint; old Account is unchanged.
    blank = AccountServiceResources(options_service_tokens={"options": "o" * 32}, ib_client_factory=lambda: remote)
    application.create_app(AccountServiceSettings(service_registry_enabled=False), blank)
    assert blank.option_broker_evidence is None and calls == [token]


@pytest.mark.parametrize("provider", [None, "wrong-provider"])
def test_active_account_projection_rejects_missing_or_foreign_native_provider(state, provider):
    inventory = NativeStockInventory("IB_POSITION_MULTI", (), True, (), TIME, TIME, "a"*64, provider_id=provider)
    with pytest.raises(OptionDomainError, match="ACCOUNT_SOURCE_IDENTITY_MISMATCH"):
        projected(replace(state, stock_inventory=inventory))
