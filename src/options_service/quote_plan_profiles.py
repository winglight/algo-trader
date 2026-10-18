"""Deterministic alternatives for one fixed quote snapshot and fixed contracts."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import decimal_value as D, decimal_string, utc_datetime
from ati_shared_sdk.common.options.economics import quote_boundary_limit, expiry_risk
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.models import OptionExecutionSpec
from ati_shared_sdk.common.options.plan_profiles import PLAN_PROFILES, profile_pin


def alternatives(base, draft, market, *, now, threshold_variant=None, stress_variant=None):
    result=[]
    for identity in PLAN_PROFILES:
        variant=deepcopy(base)
        variant.update(variant_id=identity,description=PLAN_PROFILES[identity]['name'])
        if not base['available']:
            result.append(variant)
            continue
        try:
            candidate=variant['spec']
            candidate['plan_profile']=identity
            policy=candidate['exit_policy']
            if identity == 'T06':
                require(stress_variant is not None and stress_variant.get('calculation_available'),
                    'STRESS_TERMS_REQUIRED','Declare the complete spot/time/IV stress domain, loss budget and liquidity haircut.')
                variant.update(deepcopy(stress_variant),variant_id='T06',model_kind='T06',model_template_pin=profile_pin('T06'),description=PLAN_PROFILES[identity]['name'])
                result.append(variant)
                continue
            elif identity in {'T02','T08'}:
                if identity=='T08':
                    require(policy.get('profit_gate') is not None,'PROFIT_GATE_TERMS_REQUIRED','Declare activation profit, retained profit, closing fees and slippage for T08.')
                shape=market.execution_shape
                require(shape is not None and shape.get('net_tick') is not None,'PRICE_TICK_UNKNOWN','Passive pricing requires certified net ticks.')
                by_id={q.contract_id:q for q in market.quotes}
                refs={leg['leg_id']:(D(by_id[leg['contract']['contract_id']].bid)+D(by_id[leg['contract']['contract_id']].ask))/2 for leg in candidate['legs']}
                midpoint=sum(leg['ratio']*refs[leg['leg_id']] for leg in candidate['legs'])
                crossing=D(base['entry_signed_limit'])
                limit=min(crossing,quote_boundary_limit(decimal_string(midpoint),adverse_buffer=draft['adverse_buffer'],certified_net_tick=shape['net_tick']))
                # One unit-ratio leg carries the net tick rounding difference.
                # These are allocation references, never separately sent orders.
                anchor=next(leg for leg in candidate['legs'] if abs(leg['ratio'])==1)
                refs[anchor['leg_id']]+=(limit-midpoint)/anchor['ratio']
                for leg in candidate['legs']:
                    q=by_id[leg['contract']['contract_id']]
                    require(D(q.bid)<=refs[leg['leg_id']]<=D(q.ask) and refs[leg['leg_id']]>0,
                        'PASSIVE_PRICE_OUTSIDE_QUOTE','Net tick rounding cannot produce valid passive leg references.')
                candidate['order_policy']['entry_signed_limit']=decimal_string(limit)
                candidate['order_policy']['max_adverse_slippage']='0'
                candidate['entry_policy']['trigger']='IMMEDIATE_WHEN_ELIGIBLE'
                # A passive order's resting life is explicitly bounded by the
                # already confirmed entry deadline; no indefinite waiting.
                require(now < utc_datetime(candidate['entry_policy']['entry_deadline']), 'ENTRY_WINDOW_CLOSED','The passive waiting deadline has passed.')
                if policy.get('rule'):
                    for ref in policy['rule']['leg_prices']:
                        ref['entry']=decimal_string(refs[ref['leg_id']])
                for layer in variant['price_layers']:
                    layer.update(effective_reference_price=decimal_string(refs[layer['leg_id']]),
                        pricing_basis='PASSIVE_MIDPOINT_WITH_NET_TICK_ALLOCATION')
                    if layer.get('reference'):
                        layer['reference']['entry']=decimal_string(refs[layer['leg_id']])
                variant.update(entry_signed_limit=decimal_string(limit),midpoint_reference=decimal_string(midpoint),
                    waiting_deadline=candidate['entry_policy']['entry_deadline'])
            elif identity == 'T04':
                require(candidate['entry_policy'].get('closed_bar_trigger') is not None,
                    'CLOSED_BAR_TERMS_REQUIRED','Set an explicit breakout level, timeframe and closed-bar confirmation count.')
                require(policy.get('rule') is not None and policy['rule']['mode']=='trailSpot',
                    'BREAKOUT_MODEL_PROTECTION_REQUIRED','Select fixed-distance underlying protection for T04.')
                require(threshold_variant is not None and threshold_variant.get('calculation_available'),
                    'BREAKOUT_MODEL_INPUT_REQUIRED','Calculate a quote-capped model estimate at the exact breakout threshold.')
                variant.update(deepcopy(threshold_variant),variant_id='T04',description=PLAN_PROFILES[identity]['name'],
                    model_kind='T03',confirmation_basis='CLOSED_NATIVE_STOCK_BARS_AND_FRESH_UNDERLYING_QUOTE')
                # Adoption acquires independent Risk model evidence and builds
                # the final spec. A research calculation is never executable.
                result.append(variant)
                continue
            elif identity == 'T07':
                require(policy.get('trailing_distance') is not None and D(policy['trailing_distance'])>0
                    and policy.get('trailing_activation_profit') is not None,
                    'TRAILING_TERMS_REQUIRED','Set an explicit trailing distance and activation profit in execution preferences.')
                policy['trailing_enabled']=True
                # This catalog profile follows the combination and uses the
                # profit-gated evaluator, which preserves the initial floor.
                policy['rule']=None
            elif identity == 'T09':
                require(now < utc_datetime(policy['due_at']), 'EXIT_DEADLINE_EXPIRED','Set an explicit future invalidation/holding deadline.')
                policy.update(trailing_enabled=False,trailing_activation_profit=None,trailing_distance=None,rule=None,profit_gate=None)
                variant['invalidation_basis']='CONFIRMED_HOLDING_DEADLINE_AND_FIXED_PRICE_STOP'
            else:
                # A and B must come from the retained server estimate. Native
                # entry still reacquires the first valid session quote; this
                # variant never turns a premarket model price into a market fill.
                layers=draft.get('price_layers') or []
                require(layers and all((v.get('b') or {}).get('model_price') is not None and v.get('model_valuations') for v in layers),
                    'PREMARKET_DUAL_INPUT_REQUIRED','Calculate and retain both A quote and B model estimates before selecting T10.')
                variant['premarket_comparison']=deepcopy(layers)
                variant['session_recheck_required']=True
            pin=profile_pin(identity)
            candidate['template_pins']=[p for p in candidate['template_pins'] if p['kind']!=pin['kind']]+[pin]
            spec=OptionExecutionSpec.model_validate(candidate)
            payoff=expiry_risk(spec.legs,entry_signed_price=spec.order_policy.entry_signed_limit,
                groups=spec.groups,total_fee_bound_cash=draft['total_fee_bound_cash'])
            require(not payoff.unbounded,'UNBOUNDED_RISK','The alternative requires bounded expiry risk.')
            variant['expiry_risk_cash']=dict(max_loss_cash=decimal_string(payoff.max_loss_cash),unbounded=False,
                assumed_fee_bound_cash=draft['total_fee_bound_cash'])
            variant['spec']=spec.model_dump(mode='json')
        except OptionDomainError as exc:
            variant.update(available=False,spec=None,reason_codes=[exc.code])
        except ValidationError as exc:
            errors=exc.errors()
            reason=errors[0].get('ctx',{}).get('error') if errors else None
            variant.update(available=False,spec=None,reason_codes=[getattr(reason,'code','PLAN_PROFILE_INVALID')])
        result.append(variant)
    return result
