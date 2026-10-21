"""Original M6 fixed topologies; synthetic inputs do not certify broker trading."""
from copy import deepcopy
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from algo_trader_broker_sdk.errors import BrokerCapabilityError
from algo_trader_broker_sdk.options import OptionScope
from ati_shared_sdk.common.options.canonical import digest, utc_string
from ati_shared_sdk.common.options.contract import content_hash
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.models import OptionExecutionSpec, OptionOrderGroupCommand
from ati_shared_sdk.common.options.semantics import structure_family
from src.broker_runner.options_certification import CertifiedShape, OptionCertificates
from src.orders.options_groups import OptionOrderGroupRepository
from src.risk_service.options_entry_policies import OptionEntryPolicyRule
from tests.broker_runner.test_options_certification import certificate, native

TOPOLOGIES = {
    'CALL_BUTTERFLY': [('C', '600', 1), ('C', '605', -2), ('C', '610', 1)],
    'IRON_CONDOR': [('P', '590', 1), ('P', '595', -1), ('C', '605', -1), ('C', '610', 1)],
    'IRON_BUTTERFLY': [('P', '595', 1), ('C', '600', -1), ('P', '600', -1), ('C', '605', 1)],
    'LONG_STRADDLE': [('C', '600', 1), ('P', '600', 1)],
    'LONG_STRANGLE': [('P', '595', 1), ('C', '605', 1)],
}


def inputs(family):
    fixture = json.loads((Path(__file__).parents[1] / 'orders/fixtures/options-journal.json').read_text())
    spec, command = fixture['spec'], fixture['commands'][0]
    base_leg, base_binding = deepcopy(spec['legs'][0]), deepcopy(spec['bindings'][0])
    spec['legs'], spec['bindings'], command['order_group']['legs'] = [], [], []
    for index, (right, strike, ratio) in enumerate(TOPOLOGIES[family]):
        leg, binding = deepcopy(base_leg), deepcopy(base_binding)
        leg['leg_id'] = 'advanced-' + str(index)
        leg['contract'].update(right=right, strike=strike)
        leg['contract']['contract_id'] = 'opt_' + content_hash('CanonicalContract', leg['contract'])
        leg['ratio'] = ratio
        binding.update(leg_id=leg['leg_id'], contract_id=leg['contract']['contract_id'],
            provider_contract_id='synthetic-advanced-' + str(index))
        binding['metadata_hash'] = digest(leg['contract'])
        spec['legs'].append(leg); spec['bindings'].append(binding)
        command['order_group']['legs'].append(dict(leg_id=leg['leg_id'], contract_id=leg['contract']['contract_id'],
            ratio_qty=abs(ratio), side='BUY' if ratio > 0 else 'SELL',
            position_intent='BUY_TO_OPEN' if ratio > 0 else 'SELL_TO_OPEN'))
    spec['risk_policy']['max_contracts'] = spec['groups'] * sum(abs(leg['ratio']) for leg in spec['legs'])
    spec = OptionExecutionSpec.model_validate(spec)
    command['bindings'] = spec.model_dump(mode='json')['bindings']
    command['order_group']['plan_hash'] = content_hash('OptionExecutionSpec', spec.model_dump(mode='json'))
    command['payload_hash'] = content_hash('OptionOrderGroupCommand', command)
    return spec, OptionOrderGroupCommand.model_validate(command)


@pytest.mark.parametrize('family', TOPOLOGIES)
def test_declared_advanced_topology_intake_and_exact_quantity_funding(family):
    spec, command = inputs(family)
    assert structure_family(spec.model_dump(mode='json')['legs']) == family
    accepted, frozen, permit = OptionOrderGroupRepository._validate(command, spec, 'options', None)
    assert accepted == command and frozen == spec and permit is None
    now = datetime.now(timezone.utc)
    rule = OptionEntryPolicyRule(account={k: spec.execution_target.model_dump()[k] for k in ('broker', 'environment', 'account_id')},
        policy_id='advanced-fixture', revision=1, source_ref='synthetic-only', certification='PAPER_CERTIFIED',
        underlying='SPY', structure=family, expiry_from=spec.legs[0].contract.expiry,
        expiry_through=spec.legs[0].contract.expiry, strike_min='590', strike_max='610', max_groups=spec.groups,
        max_attempts=spec.order_policy.max_attempts, max_abs_entry_price='5', required_cash_per_group='500',
        required_buying_power_per_group='500', incremental_risk_cash_per_group='500', assignment_cash_per_group='500',
        opening_fee_fixed_cash='1', opening_fee_per_contract='0.5', closing_fee_fixed_cash='1', closing_fee_per_contract='0.5',
        as_of=utc_string(now), expires_at=utc_string(now + timedelta(minutes=1)))
    request = OptionEntryRequest(context=spec.execution_target, spec=spec, command_id='synthetic-entry',
        round_id='synthetic-round', order_group_id='synthetic-group', intent_id='synthetic-intent')
    assert rule.covers(request, family)
    funding = rule.estimate(request)
    contracts = spec.groups * sum(abs(leg.ratio) for leg in spec.legs)
    assert funding.opening_fee_cash == funding.closing_fee_cash == str(1 + contracts // 2)
    assert not rule.covers(request, 'LONG_CALL')


@pytest.mark.parametrize('family', TOPOLOGIES)
def test_advanced_certificate_preserves_topology_limits_and_fixture_gate(family):
    from ati_shared_sdk.common.options.account_evidence import account_key
    spec, _ = inputs(family)
    target = spec.execution_target
    scope = OptionScope('options/1.0', account_key(target), target.profile_id,
        target.expected_generation, target.account_id, target.environment.lower())
    caps = native(scope, broker='IBKR')
    from dataclasses import replace
    from algo_trader_broker_sdk.options_capabilities import OptionCapability, OptionShapeCapability
    caps = replace(caps, shapes=(OptionShapeCapability(family,'NATIVE',
        OptionCapability('IMPLEMENTED',('ACCOUNT_CERTIFICATION_REQUIRED',),()),len(spec.legs),
        max(abs(leg.ratio) for leg in spec.legs),'0.01',False,len(spec.legs)>1,False,False),))
    shape = CertifiedShape(structure=family, net_tick='0.01', zero_net_price=False, evidence_refs=['a' * 64])
    records = OptionCertificates([certificate(caps, broker='IBKR', shapes=[shape.model_dump()], permitted_structures=[family])])
    observed = records.capabilities(caps, records.select(scope, 'IBKR', caps, server_version=180))
    actual = observed.shapes[0]
    assert actual.max_legs == len(spec.legs) and actual.max_ratio == max(abs(leg.ratio) for leg in spec.legs)
    assert actual.native_combo and actual.capability.status == 'FIXTURE_VERIFIED'
    assert observed.require_entry(scope=scope, structure=family, route='NATIVE', feed='OPRA',
        now=datetime.now(timezone.utc)) == actual


def test_alpaca_native_advanced_metadata_does_not_issue_a_certificate():
    from algo_trader_broker_adapter_alpaca_paper.options_reads import AlpacaOptionReads
    from ati_shared_sdk.common.options.account_evidence import account_key
    spec, _ = inputs('CALL_BUTTERFLY')
    target = spec.execution_target
    scope = OptionScope('options/1.0', account_key(target), target.profile_id,
        target.expected_generation, target.account_id, target.environment.lower())

    class Reader(AlpacaOptionReads):
        adapter_id = 'alpaca_paper'
        _settings = SimpleNamespace(options_feed='INDICATIVE')

        async def _option_bound(self, request):
            assert request == scope
            return SimpleNamespace(scope=scope), None, None

    caps = asyncio.run(Reader().option_capabilities(scope))
    for family, legs in TOPOLOGIES.items():
        shape = next(item for item in caps.shapes if item.structure == family)
        assert shape.max_legs == len(legs) and shape.max_ratio == max(abs(leg[2]) for leg in legs)
        assert shape.native_combo and shape.capability.status == 'IMPLEMENTED'
        assert caps.require_entry(scope=scope, structure=family, route='NATIVE', feed='OPRA',
            now=datetime.now(timezone.utc)) == shape


def test_original_butterfly_native_wire_keeps_group_ratio_and_open_close():
    """V9.2 section 2 mandatory 1:-2:1 wire, never a native submission."""
    from dataclasses import asdict
    from importlib.metadata import version
    from ib_async import Option
    from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionExecutionRequest, OptionLegIntent
    from algo_trader_broker_sdk.options_capabilities import OptionCapability, OptionShapeCapability
    from algo_trader_broker_adapter_alpaca_paper.options_orders import order_payload
    from algo_trader_broker_adapter_ibkr_paper.options_orders import build_order

    spec, _ = inputs('CALL_BUTTERFLY')
    now = datetime.now(timezone.utc)
    scope = OptionScope('options/1.0', 'a' * 64, 'ratio-wire-fixture', 1, 'ratio-wire-fixture', 'paper')
    for broker in ('alpaca', 'ibkr'):
        adapter_version = version('algo-trader-broker-adapter-' + broker + '-paper')
        bindings, contracts = [], []
        for index, leg in enumerate(spec.legs):
            native = f'00000000-0000-4000-8000-{index+1:012d}' if broker == 'alpaca' else str(800001 + index)
            symbol = f'SPY261016C00{leg.contract.strike}000'
            bindings.append(BrokerOptionBinding(broker + '_paper', adapter_version, 'paper', scope.account,
                leg.contract.contract_id, native, symbol, None if broker == 'alpaca' else 'SMART',
                utc_string(now), 'synthetic-only'))
            if broker == 'ibkr':
                contracts.append(Option(symbol='SPY', lastTradeDateOrContractMonth='20261016',
                    strike=float(leg.contract.strike), right='C', exchange='SMART', currency='USD',
                    multiplier='100', conId=int(native), localSymbol=symbol))
        for action, price in (('OPEN', '1.3'), ('CLOSE', '-1.7')):
            request = OptionExecutionRequest(**asdict(scope), command_id='synthetic-ratio-' + action,
                client_order_id='atiopt_ratio_fixture_' + action,
                plan_hash=content_hash('OptionExecutionSpec', spec.model_dump(mode='json')),
                authorization_ref='SYNTHETIC_WIRE_ONLY', quote_snapshot_ref='b' * 64,
                valid_until=utc_string(now + timedelta(seconds=30)), capability_revision='SYNTHETIC_WIRE_ONLY',
                groups=spec.groups, order_type='LMT', signed_limit=price, tif='DAY', max_slippage='0',
                legs=tuple(OptionLegIntent(leg.leg_id, binding,
                    'BUY' if (leg.ratio > 0) == (action == 'OPEN') else 'SELL', action, abs(leg.ratio))
                    for leg, binding in zip(spec.legs, bindings)))
            sides = ['BUY', 'SELL', 'BUY'] if action == 'OPEN' else ['SELL', 'BUY', 'SELL']
            if broker == 'alpaca':
                payload = order_payload(request)
                assert (payload['order_class'], payload['qty'], payload['limit_price']) == ('mleg', '2', price)
                assert [int(leg['ratio_qty']) for leg in payload['legs']] == [1, 2, 1]
                assert [leg['side'].upper() for leg in payload['legs']] == sides
                assert [leg['position_intent'] for leg in payload['legs']] == [side.lower() + '_to_' + action.lower() for side in sides]
            else:
                # Explicit synthetic DTO to inspect mapping; no certificate is installed or issued.
                shape = OptionShapeCapability('CALL_BUTTERFLY', 'NATIVE',
                    OptionCapability('PAPER_CERTIFIED', ('SYNTHETIC_WIRE_ONLY',), ('synthetic-only',)),
                    3, 2, '0.01', False, True, False, False)
                contract, order = build_order(request, contracts, 'DU1234567', 40, 801, shape)
                assert contract.secType == 'BAG' and order.action == 'BUY' and order.totalQuantity == 2
                assert str(order.lmtPrice) == price
                assert [leg.ratio for leg in contract.comboLegs] == [1, 2, 1]
                assert [leg.action for leg in contract.comboLegs] == sides
                assert [leg.openClose for leg in contract.comboLegs] == [0, 0, 0]
                assert order.openClose == ('O' if action == 'OPEN' else 'C')
