"""Run the unchanged stdio bridge with in-process HTTP mocks in a subprocess.

The bootstrap replaces dotenv BEFORE loading the bridge: no actual .env is read.
No socket or broker transport is used.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "scenario,expected_commands,expected_logins",
    [
        ("ok", 1, 1),
        ("401", 2, 2),
        ("503", 1, 1),
        ("timeout", 1, 1),
    ],
)
def test_stdio_only_retries_prior_to_dispatch_401(
    tmp_path, scenario, expected_commands, expected_logins
):
    bridge = Path(__file__).resolve().parents[1] / "scripts/run/mcp/options_stdio.py"
    bootstrap = tmp_path / "bootstrap.py"
    record = tmp_path / "counts.json"
    bootstrap.write_text("""
import json, runpy, sys, types
from pathlib import Path
import httpx
bridge, record, scenario = sys.argv[1:]
dotenv=types.ModuleType('dotenv')
dotenv.dotenv_values=lambda path: {'ADMIN_USERNAME':'fixture-admin','ADMIN_PASSWORD':'fixture-password'}
sys.modules['dotenv']=dotenv
broker=types.ModuleType('broker_tools')
broker.BY_NAME={}
broker.TOOLS=[{'name':'fixture-broker-catalog-entry'}]
sys.modules['broker_tools']=broker
counts={'login':0,'commands':0}
def upstream(request):
    if request.url.path=='/api/login':
        counts['login']+=1
        return httpx.Response(200,json={'access_token':'fixture-access'})
    assert request.url.path=='/options-api/v1/mcp'
    assert request.headers['authorization']=='Bearer fixture-access'
    counts['commands']+=1
    if scenario=='timeout': raise httpx.ReadTimeout('fixture timeout')
    if scenario=='503': return httpx.Response(503)
    if scenario=='401' and counts['commands']==1: return httpx.Response(401)
    return httpx.Response(200,json={'jsonrpc':'2.0','id':1,'result':{'tools':[]}})
original=httpx.AsyncClient
def fixture_client(*args,**kwargs):
    kwargs['transport']=httpx.MockTransport(upstream)
    return original(*args,**kwargs)
httpx.AsyncClient=fixture_client
try:
    runpy.run_path(bridge,run_name='__main__')
finally:
    Path(record).write_text(json.dumps(counts))
""")
    result = subprocess.run(
        [sys.executable, str(bootstrap), str(bridge), str(record), scenario],
        cwd=tmp_path,
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
        text=True,
        capture_output=True,
        timeout=15,
        env=os.environ.copy(),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(record.read_text()) == {
        "login": expected_logins,
        "commands": expected_commands,
    }
    assert "fixture-password" not in result.stdout + result.stderr
    assert "fixture-access" not in result.stdout + result.stderr
    response = json.loads(result.stdout)
    if scenario in {"503", "timeout"}:
        assert response["error"]["code"] == -32000
    else:
        assert response["result"]["tools"] == [{"name": "fixture-broker-catalog-entry"}]
