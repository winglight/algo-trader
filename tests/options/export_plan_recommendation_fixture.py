"""Regenerate the frontend wire fixture using the actual proposal builders."""
import importlib.util
import json
from copy import deepcopy
from pathlib import Path

from ati_shared_sdk.common.options.model_pricing import calculate_research_proposals
from src.options_service.quote_plan_profiles import alternatives
from tests.options.test_quote_plan_profiles import fixture


def exported_cases():
    draft, base, market, now = fixture()
    native = alternatives(base, draft, market, now=now)
    cases = {}

    def record(identity, current_draft, variants, layers, **extra):
        return dict(basketId=current_draft['spec']['basket_id'], draftSaved=True,
            basket=dict(draft=current_draft), advice=dict(candidate_id=identity, rationale='固定测试输入的服务端候选'),
            proposal=dict(groups=current_draft['spec']['groups'], variants=[value for value in variants if value['variant_id']==identity], price_layers=layers, **extra))

    cases['passive'] = record('T02', draft, native, base['price_layers'])
    trailing = deepcopy(base)
    trailing['spec']['exit_policy'].update(trailing_enabled=True, trailing_distance='0.2', trailing_activation_profit='0')
    trailing['spec']['exit_policy']['rule'].update(mode='trailNet', keep_take_profit=False)
    cases['trailing_without_tp'] = record('T07', draft, alternatives(trailing, draft, market, now=now), base['price_layers'])
    gated = deepcopy(base)
    gated['spec']['exit_policy'].update(rule=None, trailing_enabled=False, trailing_distance=None,
        trailing_activation_profit=None, profit_gate=dict(activation_profit_cash_per_group='20',
            retained_profit_cash_per_group='5', closing_fee_bound_cash_per_group='2', exit_slippage_bound_cash_per_group='1'))
    cases['profit_gate'] = record('T08', draft, alternatives(gated, draft, market, now=now), base['price_layers'])

    # Reuse the SDK's declared synthetic research input fixture, then execute
    # the real model calculation. Model variants intentionally return spec=None.
    root = Path(__file__).resolve().parents[3]
    source = root/'ati-shared-sdk/tests/options/test_model_pricing.py'
    module_spec = importlib.util.spec_from_file_location('pricing_fixture', source)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    legs = module.original_legs()
    assert [leg.leg_id for leg in legs] == [leg['leg_id'] for leg in draft['spec']['legs']]
    research = calculate_research_proposals(legs, module.inputs_for(legs), valuation_at='2026-10-05T14:00:00Z',
        target_at='2026-10-08T14:00:00Z', groups=draft['spec']['groups'], net_tick='0.01',
        maximum_signed_debit='4.5', adverse_buffer='0.03', total_fee_bound_cash='4',
        spreads={leg.contract.contract_id: '0.1' for leg in legs}, max_age_ms=3000, max_leg_skew_ms=1000)
    # LocalProposalService attaches the shared quote/model layers to each
    # research variant; retain a top-level-only case to exercise wire fallback.
    cases['model_research'] = record('T03', draft, research['variants'], base['price_layers'], target_at='2026-10-08T14:00:00Z')
    return dict(generated_from=['src.options_service.quote_plan_profiles.alternatives',
        'ati_shared_sdk.common.options.model_pricing.calculate_research_proposals'], cases=cases)


if __name__ == '__main__':
    output = Path(__file__).resolve().parents[2]/'frontend-options/tests/fixtures/plan-recommendation-wire.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(exported_cases(), ensure_ascii=False, indent=2)+'\n')
    print(output)
