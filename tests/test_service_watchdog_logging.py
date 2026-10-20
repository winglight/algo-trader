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
    records=rows(capsys)
    text=json.dumps(records)
    for secret in ('hide@','alpha','beta','gamma','other','hidden','abc123','unlabelled','second-sensitive'):assert secret not in text
    assert records[1]['message']=='failed: RuntimeError'
    error=records[1]['context']['exception']
    assert error['type']=='RuntimeError' and error['truncated'] is False
    assert any(frame['function']=='outer' for frame in error['stack'])
    assert error['chain'][0]['type']=='ValueError' and error['chain'][0]['relation']=='cause'
    assert any(frame['function']=='inner' for frame in error['chain'][0]['stack'])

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
    assert r['context']['reconcileCounts']['preserved_unreachable']==1
    assert r['context']['managerReturnCode']==0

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


def test_reconcile_failure_has_bounded_safe_stderr_and_manager_identity(capsys):
    stderr = '''Traceback (most recent call last):
  File "/private/customer/scripts/pool.py", line 123, in reconcile
    launch(password="source-secret", env={"TOKEN": "source-token"})
PermissionError: [Errno 13] Permission denied: '/private/user-payload'
API_TOKEN=naked-api-value
Command: docker run -e PASSWORD=command-secret user-payload
{"payload": "unlabelled-customer-data", "env": {"A": "env-value"}}
'''
    wd._log_worker_reconcile_result({
        "succeeded": False, "blocked": False, "return_code": 1,
        "desired_revision": 9, "desired_count": 3, "phase": "FAILED",
        "stderr": stderr, "stdout": "password=stdout-secret",
        "command": ["secret-command"], "env": {"PASSWORD": "env-secret"},
    })
    record = rows(capsys)[0]
    assert record["message"] == "worker pool reconcile failed"
    context = record["context"]
    assert context["managerReturnCode"] == 1
    assert context["desiredRevision"] == 9 and context["desiredCount"] == 3
    assert context["phase"] == "FAILED"
    assert context["stderrTruncated"] is False and context["stderrRedacted"] is True
    assert 'File "pool.py", line 123, in reconcile' in context["stderr"]
    assert "PermissionError" in context["stderr"] and "permission denied [Errno 13]" in context["stderr"]
    text = json.dumps(record)
    for secret in ("source-secret", "source-token", "user-payload", "naked-api-value", "command-secret",
                   "unlabelled-customer-data", "env-value", "stdout-secret", "secret-command", "env-secret", "/private/"):
        assert secret not in text
    assert "exitCode" not in text and "oomKilled" not in text
    assert json.loads(wd._diagnostic_log_path().read_text()) == record


def test_reconcile_pool_result_projection_and_new_preserved_suffix(capsys):
    wd._log_worker_reconcile_result({
        "succeeded": True, "return_code": 0,
        "stdout": "worker-2 activity unknown; preserving running worker",
        "pool_result": {
            "schemaVersion": "studio-worker-pool-action.v1", "action": "reconcile",
            "applied": False, "succeeded": True, "preserved_unreachable": 1,
            "env": {"TOKEN": "never-env"}, "command": "never-command",
            "workers": [{"workerIndex": 2, "worker": "studio-worker-2", "status": "PRESERVED_UNREACHABLE",
                         "reason": "activity_unknown", "action": "reconcile", "draining": False,
                         "payload": "never-payload", "metadata": {"secret": "never-secret"}}],
        },
    })
    record = rows(capsys)[0]
    assert record["message"] == "worker pool reconcile deferred" and record["level"] == "WARNING"
    context = record["context"]
    assert context["reconcileCounts"]["preserved_unreachable"] == 1
    worker = context["poolResult"]["workers"][0]
    assert worker == {"workerIndex": 2, "worker": "studio-worker-2", "status": "PRESERVED_UNREACHABLE",
                      "reason": "activity_unknown", "action": "reconcile", "draining": False}
    assert "never-" not in json.dumps(record)


def test_worker_exit_facts_only_when_explicitly_supplied(capsys):
    evidence = {"event": "worker_exit_evidence_persistence_unavailable", "containerId": "a" * 64,
                "exitCode": 137, "oomKilled": False, "durableEvidence": False,
                "State": {"Env": ["SECRET=never"]}, "command": "secret-command"}
    wd._log_worker_reconcile_result({"succeeded": False, "return_code": 1, "stderr": json.dumps(evidence)})
    context = rows(capsys)[0]["context"]
    assert context["managerReturnCode"] == 1
    assert context["workerExitEvidence"] == [{key: evidence[key] for key in (
        "event", "containerId", "exitCode", "oomKilled", "durableEvidence")}]
    assert "secret-command" not in json.dumps(context) and "State" not in json.dumps(context)
    # A manager exit code never establishes a worker exit code or an OOM kill.
    wd._LOG_RECENT.clear()
    wd._log_worker_reconcile_result({"succeeded": False, "return_code": 137, "stderr": "worker failure"})
    context = rows(capsys)[0]["context"]
    assert context["managerReturnCode"] == 137 and "workerExitEvidence" not in context
    assert "oomKilled" not in json.dumps(context) and "exitCode" not in json.dumps(context)


def test_stderr_bytes_and_oversized_multiline_tail(capsys):
    stderr = ("SECRET=never-first\n" + "x" * 100000 + "\n") * 2
    stderr += "Traceback (most recent call last):\n"
    stderr += '  File "/app/pool.py", line 7, in main\n'
    stderr += "ConnectionError: connection refused token=never-last\n"
    wd._log_worker_reconcile_result({"succeeded": False, "stderr": stderr.encode() + b"\xff", "return_code": None})
    context = rows(capsys)[0]["context"]
    assert context["stderrTruncated"] is True and context["outputTruncated"] is True
    assert '"pool.py", line 7, in main' in context["stderr"]
    assert "ConnectionError" in context["stderr"] and "connection refused" in context["stderr"]
    assert "never-" not in json.dumps(context)
    assert len(context["stderr"].encode()) <= wd._LOG_STDERR_MAX_BYTES
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= wd._LOG_DETAIL_MAX_BYTES


def test_exception_context_and_suppression_are_preserved_without_values(capsys):
    try:
        try:
            raise ValueError("private-inner")
        except ValueError:
            raise RuntimeError("private-outer")
    except RuntimeError as exc:
        wd._log_exception("failed", exc, key="context")
    error = rows(capsys)[0]["context"]["exception"]
    assert error["chain"][0]["relation"] == "context"
    assert error["chain"][0]["type"] == "ValueError"
    assert "private" not in json.dumps(error)
    try:
        try:
            raise ValueError("private-inner")
        except ValueError:
            raise RuntimeError("private-outer") from None
    except RuntimeError as exc:
        wd._log_exception("failed", exc, key="suppressed")
    assert "chain" not in rows(capsys)[0]["context"]["exception"]


def test_large_exception_stack_and_cycle_are_bounded(capsys):
    def nested(depth):
        if depth:
            return nested(depth - 1)
        raise RuntimeError("private-value")
    try:
        nested(wd._LOG_MAX_FRAMES + 20)
    except RuntimeError as exc:
        exc.__cause__ = exc
        wd._log_exception("failed", exc, key="deep")
    record = rows(capsys)[0]
    error = record["context"]["exception"]
    assert error["truncated"] is True and len(error["stack"]) == wd._LOG_MAX_FRAMES
    assert "private-value" not in json.dumps(record)
    assert "\n" not in record["message"] and len(record["message"]) < 100


def test_context_unknown_fields_invalid_types_and_worker_budget(capsys):
    wd._log("bounded", interval=0, context={
        "unknown": {"deep": ["secret"]}, "command": "never", "env": {"A": "never"},
        "managerReturnCode": True, "desiredRevision": 2**100,
        "exception": {"type": "ValueError", "relation": [], "stack": [{"line": "invalid"}]},
        "poolResult": {"action": [], "reason": {}, "workers": [
            {"workerIndex": index, "worker": "w" + str(index), "reason": "unknown-private-value"}
            for index in range(100)]},
    })
    context = rows(capsys)[0]["context"]
    assert "managerReturnCode" not in context and "desiredRevision" not in context
    assert len(context["poolResult"]["workers"]) == wd._LOG_MAX_WORKERS
    assert context["poolResult"]["workersTruncated"] is True
    assert "unknown" not in json.dumps(context) and "never" not in json.dumps(context)


def test_combined_context_budget(capsys):
    frames = [{"file": "f" * 39 + ".py", "function": "function_" + "a" * 31, "line": index}
              for index in range(1000)]
    evidence = {"event": "worker_exit_evidence_persistence_unavailable", "containerId": "a" * 64,
                "exitCode": 137, "oomKilled": False, "durableEvidence": False}
    wd._log("bounded", interval=0, context={
        "exception": {"type": "RuntimeError", "stack": frames},
        "stderr": "\n".join(json.dumps(evidence) for _ in range(100)),
        "poolResult": {"workers": [{"worker": "worker." * 15, "workerIndex": i, "containerId": "b" * 64,
                                     "status": "PRESERVED_UNREACHABLE", "reason": "maintenance_credentials_unavailable",
                                     "action": "reconcile", "exitCode": 137, "oomKilled": False,
                                     "draining": False} for i in range(100)]},
    })
    context = rows(capsys)[0]["context"]
    assert len(json.dumps(context, ensure_ascii=False).encode()) <= wd._LOG_DETAIL_MAX_BYTES
    assert context["exception"]["truncated"] is True
    assert context["stderrTruncated"] is True


def test_detail_sink_failures_are_nonfatal(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "not-directory"
    blocker.write_text("file")
    monkeypatch.setenv("SERVICE_WATCHDOG_STATE_PATH", str(blocker / "state.json"))
    wd._log_worker_reconcile_result({"succeeded": False, "return_code": 1, "stderr": "PermissionError: permission denied"})
    output = rows(capsys)
    assert output[0]["context"]["managerReturnCode"] == 1
    assert output[1]["message"] == "diagnostic file sink unavailable"


def test_reconcile_dedup_and_transition_remain_visible(capsys):
    failure = {"succeeded": False, "return_code": 1, "stderr": "PermissionError: permission denied"}
    wd._log_worker_reconcile_result(failure)
    wd._log_worker_reconcile_result({**failure, "desired_revision": 2})
    wd._log_worker_reconcile_result({"succeeded": True, "return_code": 0})
    assert [row["message"] for row in rows(capsys)] == ["worker pool reconcile failed", "worker pool reconcile completed"]


def test_manager_http_and_readiness_failures_keep_facts_without_payloads(capsys):
    wd._log_worker_reconcile_result({"succeeded": False, "return_code": 1, "stderr": (
        "RuntimeError: GET /containers/private-path?token=private-token failed: HTTP 404 private-response-body\n"
        "RuntimeError: studio-worker-4 did not become ready within 30.0s\n")})
    context = rows(capsys)[0]["context"]
    assert "HTTP request failed (status=404)" in context["stderr"]
    assert "worker studio-worker-4 readiness timed out after 30.0s" in context["stderr"]
    assert "private-" not in json.dumps(context)

