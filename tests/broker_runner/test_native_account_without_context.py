from contextlib import asynccontextmanager
from fastapi.testclient import TestClient
from test_runtime_account_identity import runtime
from src.broker_runner import application
from src.broker_runner.admission_control import RunnerAdmissionControl
from types import SimpleNamespace
from ati_shared_sdk.common.broker.errors import IBOrderError

def test_contextless_native_order_is_pinned_without_registration(runtime, monkeypatch):
    received=[]
    async def fake_place(request):
        received.append(request)
        raise IBOrderError('fixture stop',code='fixture_stop')
    runtime.adapter.place_stock_order=fake_place
    class Session:
        async def execute(self,*args,**kwargs):
            return SimpleNamespace(mappings=lambda:SimpleNamespace(all=lambda:[]))
    @asynccontextmanager
    async def sessions(): yield Session()
    with TestClient(runtime.app) as client:
        runtime.app.state.admission_control=RunnerAdmissionControl(None,sessions=sessions)
        response=client.post('/broker/orders/stock',json={'symbol':'AAPL','side':'BUY','quantity':1,'order_type':'MKT'})
        assert response.status_code==422
        assert len(received)==1
        assert received[0].account == 'PAPER-TEST'

import pytest
from test_runtime_account_identity import _rows

@pytest.mark.parametrize('rows,explicit_account', [([], None), (_rows('P') + _rows('L'), None), (_rows(), 'OTHER')])
def test_legacy_order_still_requires_unambiguous_native_target(runtime, rows, explicit_account):
    received=[]
    async def place(request):
        received.append(request)
        raise IBOrderError('fixture stop',code='fixture_stop')
    runtime.adapter.place_stock_order=place
    with TestClient(runtime.app) as client:
        runtime.rows=rows
        payload={'symbol':'AAPL','side':'BUY','quantity':1,'order_type':'MKT'}
        if explicit_account: payload['account']=explicit_account
        result=client.post('/broker/orders/stock',json=payload)
        assert result.status_code == 409
        assert not received


def test_gateway_switch_after_prepare_never_retargets_native_request(runtime, monkeypatch):
    received=[]
    async def place(request):
        received.append(request)
        raise IBOrderError('fixture stop',code='fixture_stop')
    runtime.adapter.place_stock_order=place
    @asynccontextmanager
    async def changed_connection(*args, **kwargs):
        runtime.rows=_rows('LIVE-TEST')
        yield
    monkeypatch.setattr(application,'ordinary_entry',changed_connection)
    with TestClient(runtime.app) as client:
        result=client.post('/broker/orders/stock',json={'symbol':'AAPL','side':'BUY','quantity':1,'order_type':'MKT'})
        assert result.status_code == 422
        assert received[0].account == 'PAPER-TEST'
        assert runtime.rows[0].account == 'LIVE-TEST'
