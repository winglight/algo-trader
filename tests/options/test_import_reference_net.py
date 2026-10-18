import json
from copy import deepcopy
from pathlib import Path

import pytest

from src.options_service.cloud_catalog import retained_reference_net


def legs():
    return json.loads((Path(__file__).resolve().parents[3]/'ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json').read_text())['plan']['spec']['legs']


def quotes(values):
    return [dict(canonical_id=leg['contract']['contract_id'],bid=bid,ask=ask) for leg,(bid,ask) in zip(legs(),values)]


def test_import_reference_preserves_decimal_leg_signs_and_never_changes_order_prices():
    source=legs();before=deepcopy(source)
    q=quotes([('1.09','1.100000000001'),('1','1.01')])
    assert retained_reference_net(source,q)=='0.100000000001'
    source[0]['ratio']=-1;source[1]['ratio']=1
    assert retained_reference_net(source,q)=='-0.08'
    assert legs()==before


@pytest.mark.parametrize('wrong',['missing','none','crossed','nonfinite','zero-ask'])
def test_unavailable_reference_is_unknown_instead_of_zero(wrong):
    q=quotes([('1','1.1'),('0.8','0.9')])
    if wrong=='missing':q.pop()
    if wrong=='none':q[0]['bid']=None
    if wrong=='crossed':q[0]['bid']='2'
    if wrong=='nonfinite':q[0]['bid']='NaN'
    if wrong=='zero-ask':q[0].update(bid='0',ask='0')
    assert retained_reference_net(legs(),q) is None
