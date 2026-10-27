"""Actual FastAPI route integration with SDK disk reader; catalog transport is isolated."""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from datetime import UTC, datetime
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from ati_shared_sdk.common.market_data.local_files import write_native_bars

@pytest.fixture
def app(tmp_path, monkeypatch):
    # Existing MarketDataCatalog also owns backfill workers; do not instantiate them.
    module=ModuleType('src.server.market_data');module.MarketDataCatalog=object
    monkeypatch.setitem(sys.modules,'src.server.market_data',module)
    spec=importlib.util.spec_from_file_location('local_bar_routes_under_test',Path(__file__).parents[1]/'src/server/routes/data.py')
    route=importlib.util.module_from_spec(spec);spec.loader.exec_module(route)
    app=FastAPI();app.include_router(route.router)
    app.state.market_data_catalog=SimpleNamespace(base_path=tmp_path)
    app.dependency_overrides[route.get_current_user]=lambda:SimpleNamespace(id='fixture')
    app.state.route=route
    return app

def test_empty_read_does_not_create_files(app,tmp_path):
    with TestClient(app) as c:
        r=c.get('/data/market/local-bars');assert r.status_code==200
        assert r.json()['items']==[] and r.json()['next_cursor'] is None
    assert list(tmp_path.iterdir())==[]

def test_native_bounds_and_pagination(app,tmp_path):
    row={'timestamp':datetime(2025,1,2,15,tzinfo=UTC),'open':2,'high':3,'low':1,'close':2,'volume':1}
    for symbol in ['A','B']:
        write_native_bars(tmp_path,symbol,'1m',[row],{'provider':'fixture'})
    with TestClient(app) as c:
        first=c.get('/data/market/local-bars?limit=1').json()
        assert first['items'][0]['symbol']=='A' and first['next_cursor']=='1'
        last=c.get('/data/market/local-bars?limit=1&cursor=1').json()
        assert last['items'][0]['symbol']=='B' and last['next_cursor'] is None
        assert c.get('/data/market/local-bars?cursor=../x').status_code==400
        assert c.get('/data/market/local-bars?limit=101').status_code==422

def test_downloads_fixed_allowlist_not_execution(app,tmp_path):
    with TestClient(app) as c:
        for filename in ['download_ib.py','download_alpaca.py','download_databento.py','README.zh.md','README.en.md']:
            r=c.get('/data/market/local-bars/downloads/'+filename)
            assert r.status_code==200 and 'attachment' in r.headers['content-disposition']
        assert c.get('/data/market/local-bars/downloads/.env').status_code==404
        assert c.post('/data/market/local-bars').status_code==405
    assert list(tmp_path.iterdir())==[]

def test_missing_catalog_503_not_empty(app):
    del app.state.market_data_catalog
    with TestClient(app) as c:assert c.get('/data/market/local-bars').status_code==503

def test_unreadable_exposes_no_path(app,tmp_path):
    directory=tmp_path/'bar_1m'/'SPY';directory.mkdir(parents=True)
    (directory/'202501_SPY_1m.parquet').write_bytes(b'broken')
    with TestClient(app) as c:
        response=c.get('/data/market/local-bars');item=response.json()['items'][0]
        assert item['status']=='unreadable' and item['start'] is None
        assert str(tmp_path) not in response.text

def test_routes_require_existing_auth(app):
    app.dependency_overrides.clear()
    with TestClient(app) as c:
        assert c.get('/data/market/local-bars').status_code in (401,403)
        assert c.get('/data/market/local-bars/downloads/download_ib.py').status_code in (401,403)
