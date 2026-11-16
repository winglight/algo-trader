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


@pytest.mark.parametrize('raw,display',[(27718.750511146332,'27718.75'),('43.387031790806745','43.39'),('1.995','2.00'),('-1.995','-2.00'),('-0.004','0.00'),('1e-7','0.00'),(0,'0.00'),(None,'null')])
def test_two_decimal_display_never_changes_the_original_native_value(raw,display):
    ctx=context();ctx['parts'][0]['data']['price']=raw
    result=resolve_facts(dict(answer='**SL {{fact:price}}**',facts=[dict(id='price',label='Stop',sources=[source('/price')])]),ctx)
    assert result['answer']=='**SL '+display+'**'
    assert result['facts'][0]['display']==display and result['facts'][0]['value']==raw
    assert ctx['parts'][0]['data']['price']==raw


@pytest.mark.parametrize('key,value',[('orderId','123.456789'),('id',123456789),('timestamp','2026-11-16T10:20:30.123456Z'),('version','1.234567'),('code','x=123.456789'),('code','123.456789')])
def test_identifiers_timestamps_and_code_are_not_rounded(key,value):
    ctx=context();ctx['parts'][0]['data'][key]=value
    result=resolve_facts(dict(answer='{{fact:reference}}',facts=[dict(id='reference',label='Reference',sources=[source('/'+key)])]),ctx)
    assert result['answer']==str(value) and result['facts'][0]['value']==value


def test_percentage_rounding_keeps_full_calculated_value_and_markdown_structure():
    ctx=context();ctx['parts'][0]['data'].update(price='101.234567',prior='100')
    result=resolve_facts(dict(answer='| Metric | Value |\n| --- | --- |\n| Change | {{fact:change}} |',facts=[dict(id='change',label='Change',operation='percent_change',sources=[source('/price'),source('/prior')])]),ctx)
    assert result['answer'].endswith('| Change | 1.23% |')
    assert result['facts'][0]['value']=='1.234567%'
