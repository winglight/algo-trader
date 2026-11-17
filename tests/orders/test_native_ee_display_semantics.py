"""Production EE notes must survive the lightweight order-list projection."""

import pytest

from ati_shared_sdk.common.orders import OrderSide
from src.orders.display_semantics import resolve_exit_reason_semantic
from src.orders.models import OrderRecord, PositionEffect
from src.orders.routes.orders import _record_list_payload
from src.server.order_views import order_list_view


LIVE_ATR_STOP_NOTES = (
    "Strategy EE hard_stop.atr_multiple requested EXIT_POSITION: atr_hard_stop_crossed. "
    "LONG market price 28109.5 <= hard stop threshold 28126.25 "
    "(entry 28221 - snapshot ATR 47.3393 * 2 = raw stop 28126.3214; "
    "risk distance 94.6786 points; effective stop 28126.25 after price normalization); "
    "breach 16.75 points; rule params: layer=risk, type=hardStop, mode=atr_multiple, "
    "unit=atr, value=2, triggerMode=realtime_price; runtime context: "
    "snapshotATR=47.3393, currentRR=-1.1777, quantity=1"
)


def native_order(notes=LIVE_ATR_STOP_NOTES, **changes):
    fields = dict(symbol="MNQ", side=OrderSide.SELL,
                  position_effect=PositionEffect.CLOSE, notes=notes, raw_payload={})
    fields.update(changes)
    return OrderRecord(**fields)


def test_live_atr_stop_reason_reaches_workspace_without_full_notes():
    order = native_order()
    payload = order_list_view(_record_list_payload(order))
    assert payload["exit_reason_semantic"] == "stop_loss"
    assert "notes" not in payload
    assert "raw_payload" not in payload
    assert order.notes == LIVE_ATR_STOP_NOTES
    assert order.raw_payload == {}


@pytest.mark.parametrize("reason", [
    "hard_stop_crossed", "percent_hard_stop_crossed", "atr_hard_stop_crossed",
])
def test_native_hard_stop_does_not_require_price_or_cost_metadata(reason):
    order = native_order(f"Strategy EE source_rule requested EXIT_POSITION: {reason}.")
    assert resolve_exit_reason_semantic(order) == "stop_loss"


@pytest.mark.parametrize("action,reason,expected", [
    ("EXIT_POSITION", "take_profit_fixed_points", "take_profit"),
    ("EXIT_POSITION", "take_profit_atr_multiple", "take_profit"),
    ("EXIT_POSITION", "take_profit_rr", "take_profit"),
    ("EXIT_POSITION", "take_profit_percent", "take_profit"),
    ("EXIT_POSITION", "take_profit_reference_price", "take_profit"),
    ("PARTIAL_EXIT", "partial_take_profit", "take_profit"),
    ("PLACE_TAKE_PROFIT", "initial_take_profit", "take_profit"),
    ("MOVE_TAKE_PROFIT", "trail_take_profit", "take_profit"),
    ("EXIT_POSITION", "time_stop_not_profitable", "timeout"),
    ("EXIT_POSITION", "time_stop_mfe_below_rr", "timeout"),
    ("EXIT_POSITION", "time_stop_max_holding", "timeout"),
    ("EXIT_POSITION", "reverse_signal", "strategy_reversal"),
    ("PARTIAL_EXIT", "reverse_signal", "strategy_reversal"),
    ("EXIT_POSITION", "session_close_flatten", "session_close"),
])
def test_existing_native_ee_trigger_contracts(action, reason, expected):
    order = native_order(f"Strategy EE source_rule requested {action}: {reason}.")
    assert resolve_exit_reason_semantic(order) == expected


@pytest.mark.parametrize("notes", [
    "atr_hard_stop_crossed", "manual note: hard stop at 28126.25",
    "Strategy EE source_rule requested NOTIFY: atr_hard_stop_crossed.",
    "Strategy EE source_rule requested FREEZE_EE: atr_hard_stop_crossed.",
    "Strategy EE source_rule requested PLACE_TAKE_PROFIT: atr_hard_stop_crossed.",
    "Strategy EE source_rule requested PARTIAL_EXIT: session_close_flatten.",
    "Strategy EE source_rule requested EXIT_POSITION: atr_hard_stop_crossed_unknown.",
    "Strategy EE source_rule requested EXIT_POSITION: take_profit_missing_entry_atr.",
    "Strategy EE source_rule requested EXIT_POSITION: unknown_reason.",
])
def test_unknown_or_non_exit_evidence_does_not_invent_a_trigger(notes):
    assert resolve_exit_reason_semantic(native_order(notes)) is None


def test_explicit_open_and_session_reasons_keep_precedence():
    assert resolve_exit_reason_semantic(native_order(position_effect=PositionEffect.OPEN)) is None
    order = native_order(ee_rule_id="no_overnight_positions")
    assert resolve_exit_reason_semantic(order) == "session_close"


@pytest.mark.parametrize('reason', ['required_reference_stop_missing','required_reference_take_profit_missing',
                                  'invalid_reference_stop','invalid_reference_take_profit'])
def test_protection_failure_is_not_labelled_as_normal_stop_loss(reason):
    order=native_order(f'Strategy EE copilot-stop requested EXIT_POSITION: {reason}.',
        raw_payload={'metadata':{'avg_cost':27385.5}},side=OrderSide.BUY,fill_price=27386.25)
    assert resolve_exit_reason_semantic(order)=='protection_failure'
    assert order_list_view(_record_list_payload(order))['exit_reason_semantic']=='protection_failure'
