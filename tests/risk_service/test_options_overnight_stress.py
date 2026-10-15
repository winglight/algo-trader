"""The six carry shocks run the American pricer with declared test evidence."""
import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as N

from src.risk_service.options_overnight import stress_rows,carry_revocation_reason,inventory_hash,exit_hash
from ati_shared_sdk.common.options.canonical import utc_datetime


def test_six_stress_nodes_use_next_open_and_adverse_liquidation():
    path = Path(__file__).resolve().parents[3] / 'ati-shared-sdk/tests/options/test_model_pricing.py'
    module_spec = importlib.util.spec_from_file_location('carry_pricing_fixture', path)
    fixture = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(fixture)
    legs = fixture.original_legs()
    evidence = N(model_inputs=fixture.inputs_for(legs), market=N(quotes=[
        N(contract_id=leg.contract.contract_id, bid='3' if leg.ratio > 0 else '1',
          ask='3.1' if leg.ratio > 0 else '1.1') for leg in legs]))
    spec = N(legs=legs, groups=2, entry_policy=N(schedule=N(stress_spot_percent='2', stress_iv_points='5')))
    rows = stress_rows(spec, evidence, '2026-10-06T13:30:00Z', Decimal('1.9'))
    assert {(r['spot_shock_percent'], r['iv_shift_points']) for r in rows} == {
        ('-2', '-5'), ('-2', '5'), ('0', '-5'), ('0', '5'), ('2', '-5'), ('2', '5')}
    assert {r['underlying_price'] for r in rows} == {'588', '600', '612'}
    assert len({r['liquidation_value'] for r in rows}) > 3
    for result in rows:
        assert Decimal(result['extra_pnl_cash']) == (Decimal(result['liquidation_value']) - Decimal('1.9')) * 200
    assert min(Decimal(r['extra_pnl_cash']) for r in rows) < 0


def test_carry_requires_a_fresh_closing_checkpoint_but_survives_the_night():
    details=N(session=N(actual_legs=[]),exit_policy_override=None,spec=N(exit_policy=N(model_dump=lambda **kw:{})))
    details.overnight_approval=dict(inventory_hash=inventory_hash(details),exit_policy_hash=exit_hash(details),
        default_due_at='2026-10-05T19:45:00Z',approved_at='2026-10-05T19:00:00Z',last_checked_at='2026-10-05T19:44:30Z')
    assert carry_revocation_reason(details,utc_datetime('2026-10-06T13:00:00Z')) is None
    details.overnight_approval['last_checked_at']='2026-10-05T19:40:00Z'
    assert carry_revocation_reason(details,utc_datetime('2026-10-05T19:42:00Z')) is None
    assert carry_revocation_reason(details,utc_datetime('2026-10-05T19:45:00Z'))=='OVERNIGHT_REVIEW_STALE'
    assert carry_revocation_reason(details,utc_datetime('2026-10-06T13:00:00Z'))=='OVERNIGHT_REVIEW_STALE'


def test_intraday_approval_needs_one_real_closing_checkpoint_and_never_survives_changed_holding():
    details=N(session=N(actual_legs=[]),exit_policy_override=None,spec=N(exit_policy=N(model_dump=lambda **kw:{})))
    details.overnight_approval=dict(inventory_hash=inventory_hash(details),exit_policy_hash=exit_hash(details),
        default_due_at='2026-10-05T19:45:00Z',approved_at='2026-10-05T14:00:00Z',last_checked_at='2026-10-05T14:00:00Z')
    assert carry_revocation_reason(details,utc_datetime('2026-10-05T19:44:00Z')) is None
    assert carry_revocation_reason(details,utc_datetime('2026-10-05T19:45:00Z'))=='OVERNIGHT_REVIEW_STALE'
    details.overnight_approval['last_checked_at']='2026-10-05T19:44:00Z'
    assert carry_revocation_reason(details,utc_datetime('2026-10-06T13:00:00Z')) is None
    details.overnight_approval['inventory_hash']='changed'
    assert carry_revocation_reason(details,utc_datetime('2026-10-05T14:01:00Z'))=='OVERNIGHT_HOLDING_CHANGED'
