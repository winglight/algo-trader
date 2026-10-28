"""Native exact what-if facts never silently become an admission certificate."""
from dataclasses import asdict, replace
from hashlib import sha256
import json

import pytest

from algo_trader_broker_sdk import BrokerContractError, dataclass_to_payload
from algo_trader_broker_sdk.options import (
    BrokerOptionBinding, NativeOptionCostObservation, OptionExecutionRequest, OptionLegIntent,
    OptionScope, OrderPreview, option_from_payload, option_request_hash,
)

AT = '2026-10-28T15:00:00Z'
SCOPE = OptionScope('options/1.0', 'a' * 64, 'fixture-profile', 1, 'fixture-account', 'paper')
FIELDS = dict(commission='1.30', minCommission='1.0', maxCommission='1.6', commissionCurrency='USD')


def exact_request():
    binding = BrokerOptionBinding('ibkr_paper', '0.4.0rc1', 'paper', SCOPE.account, 'opt_' + 'b'*64,
                                  '1590', 'SPY   261120C00590000', 'SMART', AT, 'fixture-catalog')
    return OptionExecutionRequest(**asdict(SCOPE), command_id='fixture-command', client_order_id='ato-fixture',
        plan_hash='c'*64, authorization_ref='fixture-authorization', quote_snapshot_ref='fixture-snapshot',
        valid_until='2026-10-28T15:00:30Z', capability_revision='fixture-capability', groups=1,
        order_type='LMT', signed_limit='1.25', tif='DAY', max_slippage='0',
        legs=(OptionLegIntent('L1', binding, 'BUY', 'OPEN', 1),))


def cost(native=None, **changes):
    args = dict(scope=SCOPE, request_hash=option_request_hash(exact_request()), observed_at=AT,
                api_version='ib_async/2.1.0;tws_server/178', native_fields=FIELDS if native is None else native)
    args.update(changes)
    return NativeOptionCostObservation.from_native(**args)


def test_old_preview_payload_is_unchanged_and_new_roundtrips():
    old = dict(source='BROKER_WHAT_IF', required_buying_power_cash='125', estimated_fee_cash='1.3',
               currency='USD', warnings=[], observed_at=AT)
    parsed = option_from_payload(OrderPreview, old)
    assert parsed.native_costs is None and dataclass_to_payload(parsed) == old
    expanded = replace(parsed, native_costs=cost())
    assert option_from_payload(OrderPreview, dataclass_to_payload(expanded)) == expanded
    assert dataclass_to_payload(parsed) == old


@pytest.mark.parametrize('fields,expected', [
    (FIELDS, ('IB_COMMISSION_FIELDS', '1.6')),
    (dict(commissionAndFees='1.30', minCommissionAndFees='1', maxCommissionAndFees='1.60',
          commissionAndFeesCurrency='USD'), ('IB_COMMISSION_AND_FEES_FIELDS', '1.6')),
    ({**FIELDS, 'commissionAndFees':'1.3', 'minCommissionAndFees':'1',
      'maxCommissionAndFees':'1.60', 'commissionAndFeesCurrency':'USD'},
      ('IB_BOTH_COMMISSION_FIELD_SETS', '1.6')),
    ({**FIELDS, 'maxCommissionAndFees':'1.59', 'commissionAndFeesCurrency':'USD'},
      ('IB_BOTH_COMMISSION_FIELD_SETS', None)),
    ({**FIELDS, 'maxCommissionAndFees':'1.7976931348623157e308', 'commissionAndFeesCurrency':'USD'},
      ('IB_BOTH_COMMISSION_FIELD_SETS', None)),
    ({**FIELDS, 'maxCommissionAndFees':'1.60', 'commissionAndFeesCurrency':'EUR'},
      ('IB_BOTH_COMMISSION_FIELD_SETS', None)),
    ({}, ('IB_NO_COMMISSION_FIELDS', None)),
])
def test_native_field_names_and_alias_conflicts_are_preserved(fields, expected):
    evidence = cost(fields)
    assert (evidence.field_basis, evidence.max_cash) == expected
    assert json.loads(evidence.raw_evidence_json)['native_fields'] == fields
    assert evidence.coverage == 'EXACT_WHAT_IF_ORDER_ONLY'


@pytest.mark.parametrize('value', ['1.7976931348623157e308', 'NaN', 'Infinity', '-0.1',
                                   '1e-999999999', '1e999999999', '1.1234567890123', None])
def test_unknown_native_max_is_not_a_point_estimate_or_zero(value):
    evidence = cost({**FIELDS, 'maxCommission':value})
    assert evidence.max_cash is None
    assert evidence.estimate_cash == '1.3'


def test_explicit_native_zero_remains_an_observation_not_an_unknown_fallback():
    evidence = cost(dict(commission='0', minCommission='0', maxCommission='0', commissionCurrency='USD'))
    assert (evidence.estimate_cash, evidence.min_cash, evidence.max_cash) == ('0', '0', '0')


@pytest.mark.parametrize('field,value', [
    ('max_cash','1.59'), ('min_cash','0.1'), ('estimate_cash','1.29'), ('currency','EUR'),
    ('field_basis','IB_COMMISSION_AND_FEES_FIELDS'), ('api_version','different'),
    ('observed_at','2026-10-28T15:00:01Z'), ('request_hash','d'*64),
    ('native_evidence_sha256','e'*64), ('scope', replace(SCOPE, expected_generation=2)),
])
def test_changed_normalized_values_or_scope_cannot_replay_original_evidence(field, value):
    with pytest.raises(BrokerContractError):
        replace(cost(), **{field:value})


def test_rehashed_raw_tampering_still_must_match_native_cost_fields():
    evidence = cost()
    raw = json.loads(evidence.raw_evidence_json)
    raw['native_fields']['maxCommission'] = '0.5'
    changed = json.dumps(raw, sort_keys=True, separators=(',',':'), ensure_ascii=False)
    with pytest.raises(BrokerContractError, match='differ from raw'):
        replace(evidence, raw_evidence_json=changed, native_evidence_sha256=sha256(changed.encode()).hexdigest())
    raw = json.loads(evidence.raw_evidence_json)
    raw['scope']['expected_generation'] = True
    changed = json.dumps(raw, sort_keys=True, separators=(',',':'), ensure_ascii=False)
    with pytest.raises(BrokerContractError, match='changed request or context'):
        replace(evidence, raw_evidence_json=changed, native_evidence_sha256=sha256(changed.encode()).hexdigest())


@pytest.mark.parametrize('field,value', [
    ('groups',2), ('signed_limit','1.26'), ('authorization_ref','other'),
    ('quote_snapshot_ref','other'), ('valid_until','2026-10-28T15:00:31Z'),
    ('profile_id','different'), ('expected_generation',2), ('command_id','different'),
    ('capability_revision','different'), ('client_order_id','ato-different'),
])
def test_full_exact_request_fingerprint_rejects_mutations(field, value):
    request = replace(exact_request(), **{field:value})
    with pytest.raises(BrokerContractError, match='another exact request'):
        cost().require_request(request)


def test_unicode_scope_hash_uses_documented_utf8_canonical_serialization():
    request = replace(exact_request(), profile_id='fixture-期权')
    expected = sha256(json.dumps(dataclass_to_payload(request), sort_keys=True,
                      separators=(',',':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    assert option_request_hash(request) == expected


def test_preview_must_match_observation_time_source_and_point_estimate():
    with pytest.raises(BrokerContractError, match='disagree'):
        OrderPreview('BROKER_WHAT_IF', '125', '1.3', 'USD', (), '2026-10-28T15:00:01Z', cost())
    with pytest.raises(BrokerContractError, match='disagree'):
        OrderPreview('LOCAL_ESTIMATE', '125', '1.3', 'USD', (), AT, cost())
    with pytest.raises(BrokerContractError, match='disagree'):
        OrderPreview('BROKER_WHAT_IF', '125', '1.6', 'USD', (), AT, cost())


def test_callback_after_exact_request_deadline_is_not_usable():
    late = cost(observed_at='2026-10-28T15:00:31Z')
    with pytest.raises(BrokerContractError, match='after the exact request expired'):
        late.require_request(exact_request())
