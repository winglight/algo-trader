from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import Mock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.close_authorization import build_close_authorization
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.market import OptionMarketEvidence, OptionMarketQuery
from ati_shared_sdk.common.options.models import ExecutionTarget, Quote
from ati_shared_sdk.common.options.protection import evaluate_protection, ProtectionEvaluation
from ati_shared_sdk.common.options.canonical import digest
from tests.orders.test_options_groups_mariadb import inputs


def scenario():
    now = datetime.now(timezone.utc)
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    spec = spec.model_copy(update={'exit_policy': spec.exit_policy.model_copy(update={'due_at': utc_string(now+timedelta(hours=1))})})
    quotes = []
    for leg in spec.legs:
        wire = {name: None for name in Quote.model_fields}
        wire.update(contract_id=leg.contract.contract_id, bid='2' if leg.ratio > 0 else '1',
                    ask='2.1' if leg.ratio > 0 else '1.1', bid_size=10, ask_size=10, as_of=utc_string(now),
                    received_at=utc_string(now), provider=target.broker, feed='INDICATIVE', quality='RESEARCH_ONLY',
                    reference_pricing_allowed=True)
        quotes.append(Quote.model_validate(wire))
    query = OptionMarketQuery(context=target, legs=spec.legs, bindings=spec.bindings, purpose='PROTECTION',
                             max_age_ms=3000, max_leg_skew_ms=1000)
    wire = dict(query=query.model_dump(mode='json'), snapshot_id='market', feed='INDICATIVE',
        quotes=[quote.model_dump(mode='json') for quote in quotes], missing_contract_ids=[], observed_at=utc_string(now),
        expires_at=utc_string(now+timedelta(seconds=3)), capability_revision='capability', capability_status='IMPLEMENTED',
        executable=True, quality_reasons=[])
    market = OptionMarketEvidence(snapshot_hash=digest(wire), **wire)
    stale = N(complete=True, observation=N(execution_target=target),
              require_fresh=Mock(side_effect=OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'old native observation')))
    details = N(spec=spec, session=N(actual_legs=[N(leg_id=leg.leg_id, signed_contracts=spec.groups*leg.ratio) for leg in spec.legs],
        effective_stop_value=spec.exit_policy.initial_stop_value, highwater_value=None, execution_target=target,
        active_close_group_id=None), account_evidence=stale,
        orders_evidence=N(ownership=N(complete=True, as_of=utc_string(now), unresolved_order_refs=[]),
                          query=N(context=target), groups=[], opening_fills=[]),
        health_reasons=[], close_reason=None, trailing_active=False, leg_stops={}, leg_targets={}, underlying_stop=None,
        exit_policy_override=None, effective_due_at=None, requested_groups=None, active_close_intent_id='close',
        residual_exit=False, recovery=None, replacement_receipt=None, market_evidence=market)
    return now, details, market


def test_quote_trigger_can_observe_owned_fills_but_cannot_mint_a_close_permit_from_stale_account():
    now, details, market = scenario()
    _, strict_value, _, strict_reasons = evaluate_protection(details, market, now=now)
    assert strict_value is None and 'ACCOUNT_SNAPSHOT_STALE' in strict_reasons
    _, observed_value, _, reasons = evaluate_protection(details, market, now=now, observation_only=True)
    assert observed_value is not None and 'ACCOUNT_REFRESH_REQUIRED_BEFORE_DISPATCH' in reasons
    with pytest.raises(OptionDomainError, match='ACCOUNT_SNAPSHOT_STALE'):
        build_close_authorization(details, now=now, group_id='group', command_id='command', permit_id='permit')


def test_unresolved_owned_quantities_cannot_be_valued_even_for_a_trigger():
    now, details, market = scenario()
    details.orders_evidence.groups = [N(order_group=N(action='OPEN', reservation_id='fixture'),
                                         progress_reasons=['ORDER_STATE_UNRESOLVED'])]
    _, value, _, reasons = evaluate_protection(details, market, now=now, observation_only=True)
    assert value is None and 'OWNERSHIP_REVIEW_REQUIRED' in reasons


def test_observational_evaluation_is_explicit_and_preserves_old_private_wire_by_default():
    fields = dict(evaluated_at=utc_string(datetime.now(timezone.utc)), action='HOLD', reason=None,
        liquidation_value='1', entry_signed_premium=None, market_snapshot_hash=None,
        orders_checkpoint='orders', account_checkpoint='account', quality_reasons=[])
    assert 'input_mode' not in ProtectionEvaluation(**fields).model_dump(mode='json')
    assert ProtectionEvaluation(**fields, input_mode='OWNED_FILL_OBSERVATION').model_dump(mode='json')['input_mode'] == 'OWNED_FILL_OBSERVATION'
