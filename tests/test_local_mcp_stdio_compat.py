"""Subprocess stdio bridge test: scoped file only, no login or hidden tools."""

import json
import os
from pathlib import Path
import subprocess
import sys
import pytest


@pytest.mark.parametrize("token_status", [200, 400])
def test_callback_closes_only_after_options_credentials_are_saved(tmp_path, monkeypatch, capsys, token_status):
    import io
    import runpy
    from urllib.parse import parse_qs, urlencode, urlsplit
    import httpx

    bridge = Path(__file__).resolve().parents[1] / "scripts/run/mcp/options_stdio.py"
    authorize = runpy.run_path(str(bridge))["authorize"]
    credentials = tmp_path / "client.json"
    callback = {}
    issuer = "http://127.0.0.1:5173"
    resource = issuer + "/options-api/v1/mcp"
    scopes = ("local-options:connect", "local-options:read")
    def upstream(request):
        if request.url.path.endswith("/register"):
            assert json.loads(request.content)["scope"] == " ".join(scopes)
            return httpx.Response(201, json={"client_id": "fixture-client"})
        fields = parse_qs(request.content.decode())
        assert fields["resource"] == [resource] and fields["code"] == ["fixture-code"]
        return httpx.Response(token_status, json={
            "scope": " ".join(scopes), "expires_in": 900,
            "access_token": "lmcp_access_fixture", "refresh_token": "lmcp_refresh_fixture",
        })

    class CallbackServer:
        server_port = 34567
        def __init__(self, address, handler):
            self.handler = handler
        def handle_request(self):
            link = capsys.readouterr().err.splitlines()[-1]
            query = parse_qs(urlsplit(link).query)
            assert query["resource"] == [resource]
            request = self.handler.__new__(self.handler)
            request.path = "/callback?" + urlencode({"state": query["state"][0], "iss": issuer, "code": "fixture-code"})
            request.wfile = io.BytesIO()
            request.send_response = lambda status: callback.update(status=status, saved=credentials.exists())
            request.send_header = lambda key, value: None
            request.end_headers = lambda: None
            request.do_GET()
            callback["body"] = request.wfile.getvalue()
        def server_close(self):
            pass

    original_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original_client(transport=httpx.MockTransport(upstream), **kwargs))
    monkeypatch.setitem(authorize.__globals__, "HTTPServer", CallbackServer)
    if token_status == 200:
        authorize(credentials, issuer, scopes, resource_name="options", manual=True)
        assert callback["status"] == 200 and callback["saved"]
        assert b"window.close()" in callback["body"] and b"location.replace(" in callback["body"]
    else:
        with pytest.raises(ValueError):
            authorize(credentials, issuer, scopes, resource_name="options", manual=True)
        assert callback["status"] == 502 and not callback["saved"]
        assert b"window.close()" not in callback["body"]


@pytest.mark.parametrize(
    "scenario,commands,refreshes",
    [("ok", 1, 0), ("401", 2, 1), ("503", 1, 0), ("timeout", 1, 0), ("403", 1, 0)],
)
def test_stdio_only_refreshes_pre_dispatch_auth_refusal(tmp_path, scenario, commands, refreshes):
    bridge = Path(__file__).resolve().parents[1] / "scripts/run/mcp/options_stdio.py"
    credentials = tmp_path / "client.json"
    record = tmp_path / "counts.json"
    bootstrap = tmp_path / "bootstrap.py"
    credentials.write_text(
        json.dumps(
            {
                "issuer": "https://trading.example.test",
                "resource": "https://trading.example.test/automation/mcp",
                "client_id": "fixture-client",
                "access_token": "lmcp_access_fixture",
                "refresh_token": "lmcp_refresh_fixture",
                "scope": "local-runtime:connect local-runtime:read",
                "expires_at": 9999999999,
            }
        )
    )
    credentials.chmod(0o600)
    bootstrap.write_text("""
import json,runpy,sys
from pathlib import Path
import httpx
bridge,credentials,record,scenario=sys.argv[1:]
counts={'login':0,'commands':0,'refresh':0}
def upstream(request):
    assert request.url.host=='trading.example.test'
    assert request.url.path!='/api/login'
    if request.url.path=='/api/auth/mcp/oauth/token':
        counts['refresh']+=1
        assert b'grant_type=refresh_token' in request.content
        return httpx.Response(200,json={'access_token':'lmcp_access_rotated','refresh_token':'lmcp_refresh_rotated','scope':'local-runtime:connect local-runtime:read','expires_in':900})
    assert request.url.path=='/automation/mcp'
    counts['commands']+=1
    if scenario=='timeout':raise httpx.ReadTimeout('fixture')
    if scenario in {'403','503'}:return httpx.Response(int(scenario))
    if scenario=='401' and counts['commands']==1:return httpx.Response(401)
    if scenario=='401':assert request.headers['authorization']=='Bearer lmcp_access_rotated'
    return httpx.Response(200,json={'jsonrpc':'2.0','id':1,'result':{'tools':[]}})
original_async=httpx.AsyncClient;original_sync=httpx.Client
httpx.AsyncClient=lambda *a,**k:original_async(*a,transport=httpx.MockTransport(upstream),**k)
httpx.Client=lambda *a,**k:original_sync(*a,transport=httpx.MockTransport(upstream),**k)
sys.argv=[bridge,'--credentials',credentials]
try:runpy.run_path(bridge,run_name='__main__')
finally:Path(record).write_text(json.dumps(counts))
""")
    result = subprocess.run(
        [sys.executable, str(bootstrap), str(bridge), str(credentials), str(record), scenario],
        cwd=tmp_path,
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
        text=True,
        capture_output=True,
        timeout=15,
        env=os.environ.copy(),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(record.read_text()) == {
        "login": 0,
        "commands": commands,
        "refresh": refreshes,
    }
    assert (
        "lmcp_access_" not in result.stdout + result.stderr
        and "lmcp_refresh_" not in result.stdout + result.stderr
    )
    output = json.loads(result.stdout)
    if scenario in {"503", "403", "timeout"}:
        assert output["error"]["code"] == -32000
    else:
        assert output["result"]["tools"] == []


@pytest.mark.parametrize("kind", ["missing", "public-mode", "symlink", "audience", "remote-http"])
def test_stdio_rejects_unsafe_credentials_without_reading_admin_env(tmp_path, kind):
    bridge = Path(__file__).resolve().parents[1] / "scripts/run/mcp/options_stdio.py"
    credentials = tmp_path / "client.json"
    data = {
        "issuer": "https://trading.example.test",
        "resource": "https://trading.example.test/automation/mcp",
        "client_id": "client",
        "access_token": "lmcp_secret",
        "refresh_token": "lmcp_refresh_secret",
    }
    if kind == "audience":
        data["resource"] = "https://attacker.example.test/automation/mcp"
    if kind == "remote-http":
        data["issuer"] = "http://remote.example.test"
        data["resource"] = data["issuer"] + "/automation/mcp"
    if kind != "missing":
        credentials.write_text(json.dumps(data))
        credentials.chmod(0o600)
    if kind == "public-mode":
        credentials.chmod(0o644)
    if kind == "symlink":
        target = tmp_path / "target"
        credentials.rename(target)
        credentials.symlink_to(target)
    (tmp_path / ".env").write_text("ADMIN_USERNAME=never-login\nADMIN_PASSWORD=never-read-me\n")
    result = subprocess.run(
        [sys.executable, str(bridge), "--credentials", str(credentials)],
        cwd=tmp_path,
        input="",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert (
        not result.stdout
        and "never-read-me" not in result.stderr
        and "lmcp_secret" not in result.stderr
    )
