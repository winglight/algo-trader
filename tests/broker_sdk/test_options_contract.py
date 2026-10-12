from datetime import datetime, timezone
from pathlib import Path
import ast

import pytest

from algo_trader_broker_sdk import BrokerCapabilities, BrokerCapabilityError, BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import (
    OptionExecutionRequest, OptionHistoryPage, OptionReconciliation, OptionScope, option_from_payload,
)
from algo_trader_broker_sdk.options_capabilities import (
    OPTIONS_METHODS, OptionCapabilities, OptionCapability, OptionShapeCapability, require_options_extension,
)


@pytest.fixture
def request_payload():
    bindings = [dict(adapter_id="alpaca_paper", adapter_version="0.2.0rc1", environment="paper",
        account_scope="account", canonical_id="opt_" + character * 64, broker_contract_id="vendor-" + str(index),
        local_symbol="SPY261009C00600000" if index == 0 else "SPY261009C00605000", exchange=None,
        qualified_at="2026-10-05T14:00:00Z", metadata_version="catalog-1") for index, character in enumerate("ab")]
    return dict(protocol_version="options/1.0", execution_target="c" * 64, profile_id="paper-profile",
        expected_generation=7, account="account", environment="paper", command_id="command-1",
        client_order_id="ato-command-1", plan_hash="d" * 64, authorization_ref="reservation-1",
        quote_snapshot_ref="snapshot-1", valid_until="2026-10-05T14:00:05Z", capability_revision="cap-1",
        groups=2, order_type="LMT", signed_limit="1.3", tif="DAY", max_slippage="0",
        legs=[dict(leg_id="long", binding=bindings[0], side="BUY", position_effect="OPEN", ratio=1),
              dict(leg_id="short", binding=bindings[1], side="SELL", position_effect="OPEN", ratio=1)])


def test_strict_recursive_roundtrip_keeps_groups_ratio_and_signed_price(request_payload):
    parsed = option_from_payload(OptionExecutionRequest, request_payload)
    assert dataclass_to_payload(parsed) == request_payload
    assert parsed.groups == 2 and [leg.ratio for leg in parsed.legs] == [1, 1]


@pytest.mark.parametrize("path,value", [
    (("groups",), 2.0), (("groups",), "2"), (("groups",), True), (("groups",), 0),
    (("expected_generation",), 0), (("expected_generation",), None),
    (("signed_limit",), 1.3), (("signed_limit",), "1.30"), (("signed_limit",), "-0"),
    (("signed_limit",), "NaN"), (("signed_limit",), "1e2"),
    (("environment",), "PAPER"), (("account",), ""), (("execution_target",), ""),
    (("authorization_ref",), ""), (("quote_snapshot_ref",), ""),
    (("valid_until",), "2026-10-05T14:00:05"),
    (("legs", 0, "ratio"), 1.0), (("legs", 0, "ratio"), -1),
    (("legs", 0, "binding", "account_scope"), "other-account"),
    (("legs", 0, "binding", "environment"), "live"),
    (("legs", 0, "binding", "canonical_id"), "SPY"),
    (("legs", 0, "binding", "credential"), "injected"),
    (("legs", 0, "extra"), "ignored"), (("allowOptions",), True),
    (("legs", 0, "position_effect"), "CLOSE"),
])
def test_unsafe_wire_never_gets_coerced_or_silently_dropped(request_payload, path, value):
    node = request_payload
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(BrokerContractError):
        option_from_payload(OptionExecutionRequest, request_payload)


@pytest.mark.parametrize("field", ["account", "environment", "profile_id", "expected_generation", "authorization_ref", "quote_snapshot_ref", "capability_revision"])
def test_execution_context_is_never_optional(request_payload, field):
    request_payload.pop(field)
    with pytest.raises(BrokerContractError, match="Missing option fields"):
        option_from_payload(OptionExecutionRequest, request_payload)


def test_direct_dataclass_construction_is_also_strict(request_payload):
    parsed = option_from_payload(OptionExecutionRequest, request_payload)
    values = {name: getattr(parsed, name) for name in parsed.__dataclass_fields__}
    values["groups"] = 2.0
    with pytest.raises(BrokerContractError):
        OptionExecutionRequest(**values)
    values["groups"] = parsed.groups
    values["order_type"] = "MKT"
    with pytest.raises(BrokerContractError, match="LMT"):
        OptionExecutionRequest(**values)


@pytest.mark.parametrize("side,effect,price", [("BUY", "OPEN", "2"), ("BUY", "CLOSE", "2"), ("SELL", "OPEN", "-2"), ("SELL", "CLOSE", "-2")])
def test_single_leg_four_explicit_intents(request_payload, side, effect, price):
    request_payload["legs"] = request_payload["legs"][:1]
    request_payload["legs"][0].update(side=side, position_effect=effect)
    request_payload["signed_limit"] = price
    parsed = option_from_payload(OptionExecutionRequest, request_payload)
    assert parsed.legs[0].side == side and parsed.legs[0].position_effect == effect
    request_payload["signed_limit"] = "-2" if side == "BUY" else "2"
    with pytest.raises(BrokerContractError, match="signed limit"):
        option_from_payload(OptionExecutionRequest, request_payload)


def test_ratio_normalization_is_not_silently_rewritten(request_payload):
    for item in request_payload["legs"]:
        item["ratio"] = 2
    with pytest.raises(BrokerContractError, match="RATIO_NOT_NORMALIZED"):
        option_from_payload(OptionExecutionRequest, request_payload)


def test_old_adapter_stays_usable_but_does_not_gain_options_by_method_existence():
    class OldAdapter:
        def capabilities(self):
            return BrokerCapabilities(adapter_name="old", environment="PAPER", supports_options=True)
        async def submit_option_order(self, request):
            raise AssertionError("Legacy stub must never enable the extension")
    with pytest.raises(BrokerCapabilityError) as error:
        require_options_extension(OldAdapter())
    assert error.value.code == "OPTIONS_EXTENSION_UNAVAILABLE"
    assert "options_protocol_version" not in dataclass_to_payload(OldAdapter().capabilities())


def test_declared_extension_requires_complete_protocol_surface():
    class Declared:
        def capabilities(self):
            return BrokerCapabilities(adapter_name="new", environment="PAPER", options_protocol_version="options/1.0")
    with pytest.raises(BrokerContractError, match="incomplete"):
        require_options_extension(Declared())
    for name in OPTIONS_METHODS:
        setattr(Declared, name, lambda *args: None)
    assert isinstance(require_options_extension(Declared()), Declared)


def capability(scope, status):
    supported = OptionCapability(status, (), ("evidence-1",) if status.endswith("CERTIFIED") else ())
    unavailable = OptionCapability("UNSUPPORTED", ("NOT_IMPLEMENTED",), ())
    return OptionCapabilities(scope, "alpaca_paper", "0.2.0rc1", "cap-1", "2026-10-05T14:00:00Z",
        "2026-10-05T14:00:05Z", supported, supported, supported, supported, unavailable, supported,
        unavailable, unavailable, unavailable, supported, supported, ("OPRA",),
        (OptionShapeCapability("CALL_DEBIT_VERTICAL", "NATIVE", supported, 2, 1, "0.01", False, True, False, False),))


@pytest.mark.parametrize("status", ["UNSUPPORTED", "UNKNOWN", "DENIED", "TEMPORARILY_UNAVAILABLE"])
def test_unavailable_software_capability_cannot_enable_entry(status):
    scope = OptionScope("options/1.0", "c" * 64, "profile", 7, "account", "paper")
    cap = capability(scope, status)
    with pytest.raises(BrokerCapabilityError):
        cap.require_entry(scope=scope, structure="CALL_DEBIT_VERTICAL", route="NATIVE", feed="OPRA",
                          now=datetime(2026, 10, 5, 14, 0, 1, tzinfo=timezone.utc))


def test_capability_is_bound_to_exact_scope_time_and_feed():
    scope = OptionScope("options/1.0", "c" * 64, "profile", 7, "account", "paper")
    cap = capability(scope, "PAPER_CERTIFIED")
    arguments = dict(scope=scope, structure="CALL_DEBIT_VERTICAL", route="NATIVE", feed="OPRA",
                     now=datetime(2026, 10, 5, 14, 0, 1, tzinfo=timezone.utc))
    assert cap.require_entry(**arguments).max_legs == 2
    for override in [dict(feed="INDICATIVE"), dict(now=datetime(2026, 10, 5, 14, 0, 5, tzinfo=timezone.utc)),
                     dict(scope=OptionScope("options/1.0", "c" * 64, "profile", 8, "account", "paper"))]:
        with pytest.raises(BrokerCapabilityError):
            cap.require_entry(**{**arguments, **override})
    assert option_from_payload(OptionCapabilities, dataclass_to_payload(cap)) == cap


def test_reconciliation_does_not_claim_complete_when_lifecycle_is_missing():
    result = OptionReconciliation((), (), (), (), True, True, True, False, (), None, "2026-10-05T14:00:00Z")
    assert result.complete is False


def test_history_does_not_pass_bars_off_as_quotes():
    with pytest.raises(BrokerContractError, match="mixes dataset"):
        option_from_payload(OptionHistoryPage, dict(data_kind="QUOTE", bars=[dict(canonical_id="opt_"+"a"*64,
            time="2026-10-05T14:00:00Z", open="1", high="1", low="1", close="1", volume=1)],
            quotes=[], trades=[], next_cursor=None, complete=True, coverage="COMPLETE", source="provider",
            observed_at="2026-10-05T14:00:00Z"))


def test_broker_contract_has_no_private_sdk_pydantic_or_vendor_dependency():
    root = Path(__file__).resolve().parents[2] / "packages/broker-sdk/src/algo_trader_broker_sdk"
    for name in ("options.py", "options_capabilities.py"):
        for node in ast.walk(ast.parse((root / name).read_text())):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(("pydantic", "ati_shared_sdk", "alpaca", "ib_async", "src."))
