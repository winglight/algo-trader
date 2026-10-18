"""Bounded secret-safe diagnostics shared by Trading and Cloud."""
import asyncio
import json
import logging
from pathlib import Path
import pytest
from tools import service_watchdog as wd

@pytest.fixture(autouse=True)
def isolate(monkeypatch,tmp_path):
    monkeypatch.setenv('SERVICE_WATCHDOG_STATE_PATH',str(tmp_path/'state.json'))
    monkeypatch.setattr(wd,'_LOG_RECENT',{})
    monkeypatch.setattr(wd,'_LOG_WRITE_FAILURE_AT',float('-inf'))

def rows(capsys):return [json.loads(x) for x in capsys.readouterr().out.splitlines()]

def test_stdout_json_and_cloud_path(monkeypatch,tmp_path,capsys):
    monkeypatch.setenv('SERVICE_WATCHDOG_STATE_PATH',str(tmp_path/'cloud'/'state.json'))
    wd._log('startup',interval=0)
    record=rows(capsys)[0]
    assert json.loads((tmp_path/'cloud'/'service_watchdog'/'service_watchdog.log').read_text())==record
    assert record['logger']=='service_watchdog' and record['level']=='INFO'

def test_flush_stdout_failure_keeps_file(monkeypatch):
    calls=[]
    def fail(*a,**kw):calls.append(kw);raise BrokenPipeError()
    monkeypatch.setattr('builtins.print',fail)
    wd._log('record',interval=0)
    assert calls[0]['flush'] is True
    assert json.loads(wd._diagnostic_log_path().read_text())['message']=='record'

def test_sink_failure_nonfatal(monkeypatch,tmp_path,capsys):
    p=tmp_path/'block';p.write_text('file')
    monkeypatch.setenv('SERVICE_WATCHDOG_STATE_PATH',str(p/'state.json'))
    wd._log('a',interval=0);wd._log('b',interval=0)
    r=rows(capsys)
    assert len(r)==3 and sum(x['message']=='diagnostic file sink unavailable' for x in r)==1

def test_rotation_bounded(monkeypatch,capsys):
    monkeypatch.setattr(wd,'_LOG_MAX_BYTES',250)
    for i in range(15):wd._log(f'row {i}',interval=0)
    p=wd._diagnostic_log_path()
    assert len(list(p.parent.iterdir()))==4
    assert all(x.stat().st_size<=250 for x in p.parent.iterdir())

def test_secrets_and_complete_chained_frames(capsys):
    wd._log('redis://:hide@host/0?token=x password="alpha beta gamma" {"token":"other hidden value"} Bearer abc123',interval=0)
    def inner():raise ValueError('unlabelled-sensitive-value')
    def outer():
        try:inner()
        except ValueError as exc:raise RuntimeError('second-sensitive-value') from exc
    try:outer()
    except RuntimeError as exc:wd._log_exception('failed',exc,key='e')
    text='\n'.join(x['message'] for x in rows(capsys))
    for secret in ('hide@','alpha','beta','gamma','other','hidden','abc123','unlabelled','second-sensitive'):assert secret not in text
    assert all(x in text for x in ('in inner','in outer','ValueError','RuntimeError','Caused by:'))

def test_registry_args_not_logged(capsys):
    wd._RegistryDiagnosticHandler().emit(logging.LogRecord('registry',logging.ERROR,__file__,1,'Failed %s: %s',('collector','naked-secret'),None))
    assert 'naked-secret' not in rows(capsys)[0]['message']

def test_counters_limited_transition_visible(monkeypatch,capsys):
    clock=[100.0];monkeypatch.setattr(wd.time,'monotonic',lambda:clock[0])
    wd._log('unhealthy 1');wd._log('unhealthy 2');wd._log('recovered')
    assert len(rows(capsys))==2
    clock[0]=131;wd._log('unhealthy 3');assert len(rows(capsys))==1

def test_worker_deferral_does_not_claim_convergence(capsys):
    wd._log_worker_reconcile_result({'succeeded':True,'return_code':0,'stdout':'w health probe unavailable; preserving running worker\nw2 configuration drift deferred while jobs are active\nPASSWORD=never-print'})
    r=rows(capsys)[0]
    assert 'deferred' in r['message'] and 'never-print' not in r['message'] and r['level']=='WARNING'
    assert '"preserved_unreachable": 1' in r['message']

def test_missing_redis(monkeypatch,tmp_path,capsys):
    from tests.test_service_watchdog_discovery import collector
    c=collector(tmp_path)
    monkeypatch.setattr(wd,'_collector_registry_environment',lambda:{'REDIS_URL':'','SERVICE_DISCOVERY_REGISTRY_KEY':'','AUDIT_SERVICE_REGISTRY_KEY':''})
    c.start_discovery()
    assert c.stats()['registration_status']=='missing_redis'

def test_real_registry_failure_recovery(monkeypatch,tmp_path,capsys):
    from tests.test_service_watchdog_discovery import collector,setup_registry
    registry=setup_registry(monkeypatch);c=collector(tmp_path)
    async def run():
        c.start_discovery();await c._registration_task
        assert c.stats()['registration_status']=='registered'
        assert c.stats()['registration_last_success_at']
        registry.unavailable=True
        with pytest.raises(Exception):await c._registrar._write_registration()
        assert c.stats()['registration_status']=='failed'
        registry.unavailable=False;await c._registrar._write_registration()
        assert c.stats()['registration_status']=='registered' and c.stats()['registration_error_type'] is None
        await c.stop_discovery();assert c.stats()['registration_status']=='stopped'
    asyncio.run(run())
    assert sum('registration confirmed' in x['message'] for x in rows(capsys))==2

def test_multiline_escaped_and_cli_secrets(capsys):
    wd._log('password="first\nsecond" token="escaped\\"remaining" --password synthetic_secret', interval=0)
    output=rows(capsys)[0]['message']
    assert all(secret not in output for secret in ('first','second','escaped','remaining','synthetic_secret'))

def test_oversized_record_bounded(capsys):
    wd._log('字' * 100000, interval=0)
    record=rows(capsys)[0]
    assert record['message'].endswith('[truncated]')
    assert wd._diagnostic_log_path().stat().st_size < 70000


def test_invalid_unicode_nonfatal(capsys):
    wd._log("synthetic bad byte \udcff", interval=0)
    assert rows(capsys)[0]["message"] == "synthetic bad byte ?"
