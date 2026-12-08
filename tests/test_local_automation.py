"""Real OAuth admission and Gateway dispatch; isolated native business fixtures."""

import asyncio
from base64 import b64encode
import json
import logging
import re
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import Depends, HTTPException, Request
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.oauth_security import pkce_s256
from src.server.local_mcp_policy import ALL_SCOPES, DEFAULT_RUNTIME_SCOPES, AUTOMATION_PATH
from src.server import local_mcp_protocol as protocol
from src.server.local_automation import router
from src.server import local_automation_state as receipts
from tests import test_local_mcp_oauth as oauth_fixture
from tests.test_local_mcp_oauth import login, ORIGIN, REDIRECT, VERIFIER, OAUTH_PATH

app = oauth_fixture.app
client = oauth_fixture.client


def delegated(client, scopes=DEFAULT_RUNTIME_SCOPES, ceiling=None):
    r = client.post(
        OAUTH_PATH + "/register",
        json={
            "client_name": "bounded research fixture",
            "redirect_uris": [REDIRECT],
            "scope": " ".join(ceiling or scopes),
        },
    )
    assert r.status_code == 201, r.text
    cid = r.json()["client_id"]
    login(client)
    r = client.get(
        OAUTH_PATH + "/authorize",
        params={
            "client_id": cid,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "scope": " ".join(scopes),
            "resource": ORIGIN + AUTOMATION_PATH,
            "code_challenge": pkce_s256(VERIFIER),
            "code_challenge_method": "S256",
        },
    )
    assert r.status_code == 200, r.text
    nonce = re.search('name="csrf" value="([^"]+)"', r.text).group(1)
    # Neither a requested permission nor the offer is a grant.
    assert "checked disabled" in r.text
    assert 'value="1" checked>' not in r.text
    r = client.post(
        OAUTH_PATH + "/authorize",
        data={"csrf": nonce, "decision": "approve", **{"scope_" + s: "1" for s in scopes}},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    r = client.post(
        OAUTH_PATH + "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": cid,
            "resource": ORIGIN + AUTOMATION_PATH,
            "code": code,
            "redirect_uri": REDIRECT,
            "code_verifier": VERIFIER,
        },
    )
    assert r.status_code == 200, r.text
    assert set(r.json()["scope"].split()) == set(scopes)
    return cid, r.json()


@pytest.fixture
def hub(app):
    app.include_router(router)
    app.state.native = []

    @app.get("/services")
    async def status(user=Depends(get_current_user)):
        app.state.native.append(("status", user.username))
        return {"services": []}

    @app.post("/spec/deployments/{identity}/start")
    async def start(identity: int, request: Request, user=Depends(get_current_user)):
        app.state.native.append(("start", identity, user.roles))
        if identity == 99:
            app.state.forwarded_request_id = request.headers['x-request-id']
            await asyncio.sleep(60)
        if identity == 2:
            raise HTTPException(409, "native_risk_refusal")
        return {"deploymentId": identity, "accepted": True}

    @app.post("/spec/packages/import")
    async def import_(request: Request, user=Depends(get_current_user)):
        payload = await request.json()
        app.state.native.append(("import", payload))
        return {"accepted": True, "origin": "LOCAL_USER"}

    return app


def rpc(client, tokens, name=None, args=None, method="tools/call", **extra):
    return client.post(
        AUTOMATION_PATH,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": {"name": name, "arguments": args or {}} if name else {},
        },
        headers={"Authorization": "Bearer " + tokens["access_token"], **extra},
    )


def modern_rpc(client, tokens, method, *, name=None, arguments=None, version=protocol.VERSION,
               headers=None):
    request_headers = {
        "Authorization": "Bearer " + tokens["access_token"],
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": version,
        "Mcp-Method": method,
    }
    params = {"_meta": {protocol.VERSION_META: version, protocol.CAPABILITIES_META: {}}}
    if name is not None:
        request_headers["Mcp-Name"] = name
        params.update(name=name, arguments=arguments or {})
    return client.post(AUTOMATION_PATH, headers=request_headers | (headers or {}),
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def test_modern_discovery_and_calls_do_not_require_initialize(client, hub):
    _, tokens = delegated(client)
    discovery = modern_rpc(client, tokens, "server/discover")
    assert discovery.status_code == 200
    info = discovery.json()["result"]
    assert info["resultType"] == "complete" and protocol.VERSION in info["supportedVersions"]
    assert info["capabilities"] == {"tools": {}} and info["cacheScope"] == "private"
    assert "mcp-session-id" not in discovery.headers
    assert info["_meta"][protocol.SERVER_INFO_META]["name"] == "ati-local-automation"
    catalog = modern_rpc(client, tokens, "tools/list", headers={"Accept-Encoding": "gzip"})
    tools = catalog.json()["result"]
    assert tools["resultType"] == "complete"
    assert tools["ttlMs"] == 60000 and tools["cacheScope"] == "private"
    assert catalog.headers["content-encoding"] == "gzip"
    assert catalog.headers["vary"] == "Authorization, Accept-Encoding"
    uncoded = modern_rpc(client, tokens, "tools/list", headers={"Accept-Encoding": "gzip;q=0"})
    assert "content-encoding" not in uncoded.headers
    assert uncoded.json() == catalog.json()
    assert "local_runtime_status" in {tool["name"] for tool in tools["tools"]}
    name = "local_runtime_status"
    encoded = b64encode(name.encode()).decode()
    status = modern_rpc(client, tokens, "tools/call", name=name,
                        headers={"Mcp-Name": f"=?base64?{encoded}?="})
    assert status.json()["result"]["resultType"] == "complete"
    assert result(status) == {"services": []}


def test_modern_rejects_mismatched_headers_and_keeps_exact_oauth_scope(client, hub):
    _, tokens = delegated(client)
    name = "local_runtime_status"
    mismatch = modern_rpc(client, tokens, "tools/call", name=name, headers={"Mcp-Name": "wrong"})
    assert mismatch.status_code == 400 and mismatch.json()["error"]["code"] == -32020
    denied = modern_rpc(client, tokens, "tools/call", name="local_runtime_start")
    assert denied.status_code == 403
    future = modern_rpc(client, tokens, "ping", version="2027-01-01")
    assert future.status_code == 400 and future.json()["error"]["code"] == -32022
    assert protocol.VERSION in future.json()["error"]["data"]["supported"]
    unknown = modern_rpc(client, tokens, "unknown/method")
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == -32601
    assert hub.state.native == []


def result(response):
    assert response.status_code == 200, response.text
    body = response.json()["result"]
    assert not body.get("isError"), body
    return json.loads(body["content"][0]["text"])


def test_timed_out_native_command_is_correlated_and_not_repeated(client, hub, caplog, monkeypatch):
    from src.server import local_automation

    _, tokens = delegated(client, (*DEFAULT_RUNTIME_SCOPES, 'local-runtime:execute'))
    monkeypatch.setattr(local_automation, 'AUTOMATION_TOOL_TIMEOUT', 0.2)
    args = {'deploymentId': 99, 'idempotencyKey': 'timeout-fixture-key'}
    with caplog.at_level(logging.INFO, logger='src.server.local_mcp_oauth'):
        response = rpc(client, tokens, 'local_runtime_start', args)
    request_id = response.headers['x-ati-mcp-request-id']
    assert hub.state.forwarded_request_id == request_id
    payload = response.json()['result']
    assert payload['isError'] is True
    assert payload['_meta'] == {'ati/errorCode': 'MCP_TOOL_TIMEOUT', 'ati/requestId': request_id}
    assert f'request_id={request_id}' in caplog.text
    assert 'phase=dispatch tool=local_runtime_start' in caplog.text
    assert 'exception_type=TimeoutError tool_status=outcome_unknown' in caplog.text
    assert args['idempotencyKey'] not in caplog.text
    replay = rpc(client, tokens, 'local_runtime_start', args).json()['result']
    assert replay['isError'] is True
    command = json.loads(replay['content'][0]['text'])
    assert command['status'] == 'outcome_unknown'
    assert result(rpc(client, tokens, 'local_runtime_command', {'id': command['id']})) == command
    assert len(hub.state.native) == 1


@pytest.mark.parametrize('timeout', [False, True])
def test_admission_failure_is_correlated_before_dispatch(client, hub, caplog, monkeypatch, timeout):
    from src.server import local_mcp_oauth

    _, tokens = delegated(client)
    marker = 'private_admission_exception_marker'

    async def admission(*args):
        if timeout:
            await asyncio.sleep(60)
        raise RuntimeError(marker)

    monkeypatch.setattr(local_mcp_oauth, 'native_admission', admission)
    monkeypatch.setattr(local_mcp_oauth, 'AUTOMATION_AUTH_TIMEOUT', 0.2)
    with caplog.at_level(logging.INFO, logger='src.server.local_mcp_oauth'):
        response = rpc(client, tokens, 'local_runtime_status')
    request_id = response.headers['x-ati-mcp-request-id']
    code = 'MCP_AUTHORIZATION_TIMEOUT' if timeout else 'MCP_INTERNAL_ERROR'
    assert response.status_code == (504 if timeout else 500)
    assert response.json() == {'detail': {'code': code, 'requestId': request_id}}
    assert f'request_id={request_id}' in caplog.text
    assert 'phase=native_admission tool=local_runtime_status' in caplog.text
    assert f'exception_type={"TimeoutError" if timeout else "RuntimeError"}' in caplog.text
    assert marker not in caplog.text
    assert not hub.state.native


def test_audit_failure_preserves_confirmed_native_result(client, hub, caplog, monkeypatch):
    _, tokens = delegated(client)

    def unavailable(*args):
        raise RuntimeError('private_audit_exception_marker')

    monkeypatch.setattr(receipts, 'audit', unavailable)
    with caplog.at_level(logging.INFO, logger='src.server.local_mcp_oauth'):
        assert result(rpc(client, tokens, 'local_runtime_status')) == {'services': []}
    assert 'tool_status=completed audit_status=RuntimeError' in caplog.text
    assert 'private_audit_exception_marker' not in caplog.text


def test_unified_resource_discovery_and_no_admin_password_bypass(client, hub):
    r = client.post(AUTOMATION_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r.status_code == 401
    assert "/oauth-protected-resource/automation/mcp" in r.headers["www-authenticate"]
    meta = client.get("/.well-known/oauth-protected-resource/automation/mcp").json()
    assert meta["resource"] == ORIGIN + AUTOMATION_PATH
    tokens = login(client)
    assert (
        rpc(client, {"access_token": tokens["access_token"]}, method="tools/list").status_code
        == 401
    )


def test_unbound_research_tools_and_scopes_never_amplify(client, hub):
    manager = hub.state.license_manager
    state = manager.load_state()
    state.update(environment_id=None, runtime_lease=None, cloud_authorization={"enabled": False})
    manager.save_state(state)
    _, tokens = delegated(client, ceiling=ALL_SCOPES)
    tools = rpc(client, tokens, method="tools/list").json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"local_runtime_replay", "local_runtime_provider", "local_runtime_status"} <= names
    assert (
        not {"local_runtime_start", "local_runtime_import", "local_broker_activate_paper"} & names
    )
    assert not any(name.startswith("local_options_") for name in names)
    assert result(rpc(client, tokens, "local_runtime_status")) == {"services": []}
    for name in (
        "local_runtime_start",
        "local_runtime_stop",
        "local_runtime_import",
        "local_broker_activate_paper",
        "local_options_start",
        "local_options_activate_account",
        "made_up_tool",
    ):
        assert rpc(client, tokens, name).status_code == 403
    assert len(hub.state.native) == 1
    assert (
        client.get(
            "/services", headers={"Authorization": "Bearer " + tokens["access_token"]}
        ).status_code
        == 401
    )
    assert manager.load_state()["runtime_lease"] is None


def test_fixed_native_execution_risk_refusal_and_durable_idempotency(client, hub):
    _, tokens = delegated(client, (*DEFAULT_RUNTIME_SCOPES, "local-runtime:execute"))
    args = {"deploymentId": 1, "idempotencyKey": "start-fixture-0001"}
    first = result(rpc(client, tokens, "local_runtime_start", args))
    assert first["status"] == "completed" and first["result"]["accepted"]
    assert result(rpc(client, tokens, "local_runtime_start", args)) == first
    assert len(hub.state.native) == 1
    conflict = rpc(client, tokens, "local_runtime_start", {**args, "deploymentId": 3}).json()[
        "result"
    ]
    assert conflict["isError"] and len(hub.state.native) == 1
    args = {"deploymentId": 2, "idempotencyKey": "risk-refused-0001"}
    assert rpc(client, tokens, "local_runtime_start", args).json()["result"]["isError"]
    repeated = rpc(client, tokens, "local_runtime_start", args).json()["result"]
    assert repeated["isError"]
    second = json.loads(repeated["content"][0]["text"])
    assert second["status"] == "outcome_unknown"
    assert len(hub.state.native) == 2
    assert result(rpc(client, tokens, "local_runtime_command", {"id": first["id"]})) == first
    # No account selection or arbitrary routes can enter native calls.
    assert rpc(client, tokens, "local_runtime_start", {**args, "account": "other"}).json()[
        "result"
    ]["isError"]


def test_import_forces_local_user_source_and_keeps_audit_minimal(client, hub):
    _, tokens = delegated(client, (*DEFAULT_RUNTIME_SCOPES, "local-runtime:prepare"))
    marker = "not_for_activity_log"
    result(
        rpc(
            client,
            tokens,
            "local_runtime_import",
            {"bundle": {"fixture": marker}, "idempotencyKey": "import-fixture-01"},
        )
    )
    assert hub.state.native[-1][1] == {
        "bundle": {"fixture": marker},
        "source": "local_user",
        "overwriteExisting": False,
    }
    records = client.get(
        "/api/automation/audit",
        headers={"Authorization": "Bearer " + login(client)["access_token"]},
    ).json()
    assert records["items"][0]["tool"] == "local_runtime_import"
    assert marker not in json.dumps(records) and tokens["access_token"] not in json.dumps(records)
    assert set(records["items"][0]) == {"id", "tool", "status", "at", "request_id"}


def test_runtime_audience_and_revocation_stay_strict(client, hub):
    cid, tokens = delegated(client)
    assert (
        client.post(
            "/options-api/v1/mcp",
            headers={"Authorization": "Bearer " + tokens["access_token"]},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        ).status_code
        == 401
    )
    assert rpc(client, tokens, method="tools/list").status_code == 401
    cid, tokens = delegated(client)
    assert (
        client.post(
            OAUTH_PATH + "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": cid,
                "resource": ORIGIN + AUTOMATION_PATH,
                "refresh_token": tokens["refresh_token"],
                "scope": " ".join(ALL_SCOPES),
            },
        ).json()["error"]
        == "invalid_scope"
    )
    family = next(
        item["id"]
        for item in client.get("/api/auth/mcp/grants").json()["items"]
        if item["client_id"] == cid
    )
    assert (
        client.post(
            "/api/auth/mcp/grants/" + family + "/revoke",
            headers={"Origin": ORIGIN, "X-ATI-CSRF": "1"},
        ).status_code
        == 204
    )
    assert rpc(client, tokens, "local_runtime_status").status_code == 401
    assert hub.state.native == []


def test_local_replay_failure_is_durable_no_cloud_fallback(client, hub, monkeypatch):
    monkeypatch.delenv("LOCAL_AUTOMATION_DATA_ROOT", raising=False)
    _, tokens = delegated(client)
    args = {
        "workflow": {},
        "execution": {},
        "instrument": {},
        "symbol": "QQQ",
        "timeframe": "5m",
        "start": "2026-01-01",
        "end": "2026-01-02",
        "contextStart": "2025-12-01",
        "mode": "backtest",
        "idempotencyKey": "missing-root-001",
    }
    receipt = result(rpc(client, tokens, "local_runtime_replay", args))
    # Read durable status; no broker/Cloud request or fabricated result.
    import time

    for _ in range(50):
        state = result(rpc(client, tokens, "local_runtime_command", {"id": receipt["id"]}))
        if state["status"] != "running":
            break
        time.sleep(0.01)
    assert (
        state["status"] == "failed"
        and state["result"]["code"] == "local_replay_data_root_not_configured"
    )
    assert result(rpc(client, tokens, "local_runtime_replay", args)) == state
    assert hub.state.native == []


def test_command_reservation_atomic_owner_and_recovery(hub):
    def reserve(_):
        return receipts.reserve(
            hub, "fixture-admin", "same-key-0001", "local_runtime_start", {"deploymentId": 1}
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(reserve, range(16)))
    assert sum(fresh for _, fresh in rows) == 1
    identity = rows[0][0]["id"]
    with pytest.raises(ValueError):
        receipts.command(hub, "other-owner", identity)
    receipts.transaction(
        hub,
        lambda db: db.execute("UPDATE local_automation_commands SET process=?", ("dead-process",)),
    )
    assert receipts.command(hub, "fixture-admin", identity)["status"] == "outcome_unknown"
    for index in range(60):
        receipts.audit(hub, "fixture-admin", "local_runtime_status", "completed", str(index))
    page = receipts.events(hub, "fixture-admin")
    next_page = receipts.events(hub, "fixture-admin", page["nextCursor"])
    assert len(page["items"]) == 50 and len(next_page["items"]) == 10
    assert not {row["id"] for row in page["items"]} & {row["id"] for row in next_page["items"]}


def test_real_native_replay_via_scoped_mcp_without_cloud_credentials(
    client, hub, tmp_path, monkeypatch
):
    from ati_shared_sdk.common.historical_runtime.local_example import create_example

    window = create_example(tmp_path / "synthetic")
    folder = tmp_path / "synthetic"
    hub.state.settings = replace(
        hub.state.settings, local_automation_data_root=str(folder / "data")
    )
    import src.server.local_automation as implementation

    original = implementation.asyncio.create_subprocess_exec
    environments = []

    async def checked_spawn(*args, **kwargs):
        environments.append(kwargs["env"])
        assert not any(
            "CLOUD" in name or "TOKEN" in name or "PASSWORD" in name or "BROKER" in name
            for name in kwargs["env"]
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(implementation.asyncio, "create_subprocess_exec", checked_spawn)
    _, tokens = delegated(client)
    args = {
        name: json.loads((folder / (name + ".json")).read_text())
        for name in ("workflow", "execution", "instrument")
    }
    args.update(**window, mode="backtest", idempotencyKey="native-fixture-replay-01")
    receipt = result(rpc(client, tokens, "local_runtime_replay", args))
    import time

    for _ in range(200):
        final = result(rpc(client, tokens, "local_runtime_command", {"id": receipt["id"]}))
        if final["status"] != "running":
            break
        time.sleep(0.05)
    assert final["status"] == "completed", final
    replay = final["result"]
    assert (
        replay["origin"] == "LOCAL_USER"
        and replay["platformCertified"] is False
        and replay["cloudAuditReceipt"] is None
    )
    assert replay["nativeResult"]["processedBars"] == 78 and replay["warmup"]["bars"] == 500
    assert replay["nativeResult"]["tradeEvents"] and environments
    assert hub.state.native == []
    assert result(rpc(client, tokens, "local_runtime_replay", args)) == final
    assert len(environments) == 1


def test_replay_capacity_is_atomic_and_duplicate_keys_still_recover(hub):
    def reserve(index):
        try:
            return receipts.reserve(
                hub, "fixture-admin", f"job-{index:08}", "local_runtime_replay", {"sample": index}
            )
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(reserve, range(12)))
    accepted = [row for row in rows if isinstance(row, tuple)]
    assert (
        len(accepted) == 2
        and sum(row == "local_replay_capacity_busy" for row in rows if isinstance(row, str)) == 10
    )
    index = next(index for index, row in enumerate(rows) if isinstance(row, tuple))
    previous, fresh = receipts.reserve(
        hub, "fixture-admin", f"job-{index:08}", "local_runtime_replay", {"sample": index}
    )
    assert not fresh and previous["id"] == rows[index][0]["id"]


def test_unconfigured_hub_catalog_still_lists_tools_and_requires_local_login(client, hub):
    hub.state.settings = replace(hub.state.settings, options_mcp_public_origin="")
    assert client.get("/api/automation/catalog").status_code == 401
    response = client.get(
        "/api/automation/catalog",
        headers={"Authorization": "Bearer " + login(client)["access_token"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["endpoint"] == ORIGIN + AUTOMATION_PATH
    assert response.json()["configured"] is True
    assert response.json()["tools"]
    grants = client.get('/api/auth/mcp/grants?limit=50&offset=0',
        headers={'Authorization':'Bearer '+login(client)['access_token']})
    assert grants.status_code == 200, grants.text
    assert grants.json() == {'items': [], 'nextOffset': None}


def test_expired_unified_token_cannot_dispatch(client, hub):
    _, tokens = delegated(client)
    hub.state.local_mcp_store.transaction(
        lambda state, db: [row.update(expires=0) for row in state["tokens"]]
    )
    assert rpc(client, tokens, "local_runtime_status").status_code == 401
    assert hub.state.native == []


def test_standard_registration_without_scope_can_use_each_resource_without_grant_expansion(
    client, hub
):
    cid = client.post(
        OAUTH_PATH + "/register",
        json={"client_name": "standard client", "redirect_uris": [REDIRECT]},
    ).json()["client_id"]
    login(client)
    shown = client.get(
        OAUTH_PATH + "/authorize",
        params={
            "client_id": cid,
            "redirect_uri": REDIRECT,
            "response_type": "code",
            "resource": ORIGIN + AUTOMATION_PATH,
            "code_challenge": pkce_s256(VERIFIER),
            "code_challenge_method": "S256",
        },
    )
    assert shown.status_code == 200 and "local-runtime:research" in shown.text
    assert 'value="1" checked>' not in shown.text
    assert hub.state.local_mcp_store.grants("fixture-admin") == []


def test_denied_tool_attempt_has_safe_correlated_audit(client, hub):
    _, tokens = delegated(client)
    rejected = rpc(client, tokens, "local_runtime_start", {"payload": "private-payload-marker"})
    assert rejected.status_code == 403
    records = client.get(
        "/api/automation/audit",
        headers={"Authorization": "Bearer " + login(client)["access_token"]},
    ).json()
    assert records["items"][0]["status"] == "insufficient_scope"
    assert records["items"][0]["request_id"] == rejected.headers["x-ati-mcp-request-id"]
    assert "private-payload-marker" not in json.dumps(records)


def test_prepare_permission_can_create_only_fixed_draft(client, hub):
    @hub.post("/spec/deployments")
    async def create(request: Request, user=Depends(get_current_user)):
        payload = await request.json()
        hub.state.native.append(("create", payload))
        return {"deploymentId": 7, "status": "draft"}

    _, tokens = delegated(client, (*DEFAULT_RUNTIME_SCOPES, "local-runtime:prepare"))
    response = result(
        rpc(
            client,
            tokens,
            "local_runtime_create_deployment",
            {"packageId": 3, "versionId": 4, "idempotencyKey": "draft-only-fixture-01"},
        )
    )
    assert response["result"]["status"] == "draft"
    assert hub.state.native == [
        ("create", {"packageId": 3, "versionId": 4, "deploymentType": "FIXED_SYMBOL"})
    ]
    assert (
        rpc(
            client,
            tokens,
            "local_runtime_start",
            {"deploymentId": 7, "idempotencyKey": "start-not-authorized-01"},
        ).status_code
        == 403
    )
    assert len(hub.state.native) == 1


def test_reverse_proxy_management_alias_and_discovery_routing(client, hub):
    from pathlib import Path

    token = login(client)["access_token"]
    headers = {"Authorization": "Bearer " + token}
    assert (
        client.get("/automation/catalog", headers=headers).json()
        == client.get("/api/automation/catalog", headers=headers).json()
    )
    assert client.get("/automation/audit", headers=headers).status_code == 200
    text = (Path(__file__).parents[1] / "docker/nginx.conf").read_text()
    discovery = next(
        line.strip().split("~ ", 1)[1].rsplit(" {", 1)[0]
        for line in text.splitlines()
        if line.strip().startswith("location ~ ^/\\.well-known")
    )
    assert re.fullmatch(discovery, "/.well-known/oauth-protected-resource/automation/mcp")
    assert re.fullmatch(discovery, "/.well-known/oauth-protected-resource/options-api/v1/mcp")
    assert "location = /automation/mcp {" in text


def test_mcp_can_be_disabled_without_losing_authorization_management(client, hub, monkeypatch):
    _, tokens = delegated(client)
    monkeypatch.setenv('ATI_MCP_ENABLED', 'false')
    for endpoint in (AUTOMATION_PATH, '/options-api/v1/mcp'):
        result = client.post(endpoint, headers={'Authorization': 'Bearer ' + tokens['access_token']}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        assert result.status_code == 410
        assert result.json()['detail']['code'] == 'MCP_DISABLED'
    assert client.get('/.well-known/oauth-authorization-server').status_code == 410
    assert client.post(OAUTH_PATH + '/register', json={}).status_code == 410
    assert client.post(OAUTH_PATH + '/token', data={}).status_code == 410
    # Owner remains logged in and can revoke previous client grants.
    result = client.get('/api/auth/mcp/grants')
    assert result.status_code == 200
    family = result.json()['items'][0]['id']
    result = client.post('/api/auth/mcp/grants/' + family + '/revoke', headers={'Origin': ORIGIN, 'X-ATI-CSRF': '1'})
    assert result.status_code == 204


def test_runtime_oauth_remains_available_without_options(client, hub, monkeypatch):
    monkeypatch.setenv('ATI_OPTIONS_ENABLED', 'false')
    _, tokens = delegated(client)
    result = rpc(client, tokens, method='tools/list')
    assert result.status_code == 200
    metadata = client.get('/.well-known/oauth-authorization-server').json()
    assert all(scope.startswith('local-runtime:') for scope in metadata['scopes_supported'])
