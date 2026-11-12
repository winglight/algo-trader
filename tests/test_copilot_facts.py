import pytest
from src.copilot_service.facts import resolve_facts
from src.copilot_service.repository import CopilotError


def context():return dict(scope={'timeframe':'5m'},parts=[dict(id='native-price:actual-content-hash',data={'price':'100.25','prior':'100','zero':0,'timestamp':'2026-11-12T00:00:00Z'})])
def source(path):return dict(evidenceRef='native-price:actual-content-hash',pointer=path)


def test_values_and_arithmetic_are_resolved_from_exact_frozen_native_sources():
    value=resolve_facts(dict(answer='当前参考价 {{fact:price}}，相对变化 {{fact:change}}。',facts=[dict(id='price',label='报价',sources=[source('/price')],value='9999'),dict(id='change',label='变动比例',operation='percent_change',sources=[source('/price'),source('/prior')])]),context())
    assert value['answer']=='当前参考价 100.25，相对变化 0.25%。'
    assert value['facts'][0]['value']=='100.25','Model-provided numeric value never wins over native facts'
    assert value['evidenceRefs']==['native-price:actual-content-hash']


@pytest.mark.parametrize('answer,facts',[
    ('Current price is 9999',[]),
    ('Current price is {{fact:missing}}',[]),
    ('{{fact:price}}',[dict(id='price',label='Quote',sources=[source('/absent')])]),
    ('{{fact:price}}',[dict(id='price',label='Quote 9999',sources=[source('/price')])]),
    ('{{fact:price}}',[dict(id='price',label='Quote',sources=[dict(evidenceRef='invented',pointer='/price')])]),
    ('{{fact:price}}',[dict(id='price',label='Ratio',operation='ratio',sources=[source('/price'),source('/zero')])]),
])
def test_unsupported_numeric_assertions_forged_references_and_invalid_calculations_fail(answer,facts):
    with pytest.raises(CopilotError):resolve_facts(dict(answer=answer,facts=facts),context())
