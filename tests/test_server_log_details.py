"""Real router/reader/auth tests using synthetic local logs only."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from ati_shared_sdk.app_logging import LoggingConfig
from ati_shared_sdk.common.http_security import create_access_token
from ati_shared_sdk.common.log_reader import LogReader
from src.server import log_details as details
from src.server.middleware import AuthMiddleware

# Load the real system router without importing every unrelated trading route.
_spec = importlib.util.spec_from_file_location(
    "src.server.routes.log_detail_system_routes", Path(__file__).parents[1] / "src/server/routes/system.py"
)
system = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(system)


@pytest.fixture(params=["source", "release-cleaned"])
def route_variant(request, tmp_path, monkeypatch):
    """Exercise HTTP against both source and the actual release transformation."""
    if request.param == "source":
        return system
    root = Path(__file__).parents[1]
    cleanup_spec = importlib.util.spec_from_file_location(
        "log_test_cleanup", root / "docker/cleanup_source.py"
    )
    cleanup = importlib.util.module_from_spec(cleanup_spec)
    cleanup_spec.loader.exec_module(cleanup)
    staged = tmp_path / "app/src/server/routes/system.py"
    staged.parent.mkdir(parents=True)
    staged.write_text((root / "src/server/routes/system.py").read_text())
    cleanup.process_file(str(staged))
    spec = importlib.util.spec_from_file_location("src.server.routes.release_cleaned_system_routes", staged)
    packaged = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packaged)
    monkeypatch.setitem(globals(), "system", packaged)
    return packaged


def token(username="owner", roles=("admin",), expiry=60):
    return create_access_token(username, secret="synthetic-log-test-secret", expire_minutes=expiry, roles=roles)


def headers(username="owner", roles=("admin",), expiry=60):
    return {"Authorization": f"Bearer {token(username, roles, expiry)}"}


def record(message="cache unavailable", **fields):
    return {
        "timestamp": "2026-10-15T05:00:00+00:00", "level": "ERROR",
        "message": message, "logger": "strategy_spec", "request_id": "synthetic-request",
        **fields,
    }


@pytest.fixture
def env(tmp_path, route_variant):
    log_dir = tmp_path / "logs" / "api"
    log_dir.mkdir(parents=True)
    config = LoggingConfig(module_name="api", log_dir=log_dir)
    path = config.resolve_log_path()
    path.write_text(json.dumps(record(coverage={"gaps": [{"required": 60, "available": 24}]})) + "\n")
    app = FastAPI()
    app.state.settings = SimpleNamespace(jwt_secret="synthetic-log-test-secret")
    app.state.resources = SimpleNamespace(logging_config=config)
    app.state.auth_optional = False
    app.add_middleware(AuthMiddleware, secret=app.state.settings.jwt_secret)
    app.include_router(system.router)
    # Existing tests verify the complete historical query contract explicitly.
    # Progressive first-view behavior is covered separately below.
    return SimpleNamespace(app=app, client=TestClient(app), path=path, root=tmp_path / "logs")


def listed(env, module=None):
    params = {"summary_only": "true", "progressive": "false"}
    if module:
        params["module"] = module
    response = env.client.get("/system/logs", params=params, headers=headers())
    assert response.status_code == 200, response.text
    return response.json()


def detail(env, log_id, auth=None):
    return env.client.get(f"/system/logs/details/{log_id}", headers=auth or headers())


def test_summary_opt_in_is_lazy_and_legacy_payload_unchanged(env, monkeypatch):
    content = record(exc_info="Traceback (most recent call last):\nSyntheticError", coverage={"gaps": [1]})
    env.path.write_text(json.dumps(content) + "\nplain legacy record\n")
    def forbidden(*args, **kwargs):
        raise AssertionError("list must not resolve details")
    monkeypatch.setattr(system, "read_detail", forbidden)
    result = listed(env)
    assert result["pagination"]["total"] == 2
    for item in result["entries"]:
        assert set(item) == {"timestamp", "level", "message", "logger", "request_id", "sequence", "log_id", "module"}
        assert item["module"] == "api"
        assert "Traceback" not in json.dumps(item)
    legacy = env.client.get("/system/logs", headers=headers()).json()["entries"]
    assert legacy[0]["context"]["exc_info"] == content["exc_info"]
    assert legacy[1]["raw"] == "plain legacy record"
    assert "log_id" not in legacy[0]


def test_single_requested_detail_has_real_stack_and_coverage(env):
    stack = "Traceback (most recent call last):\n  File 'worker.py', line 10\nRuntimeError: fixture"
    env.path.write_text(json.dumps(record(exc_info=stack, coverage={"gaps": [{"missing": 36}]}, recovery="queued")) + "\n")
    log_id = listed(env)["entries"][0]["log_id"]
    response = detail(env, log_id)
    assert response.status_code == 200
    payload = response.json()
    assert payload == {"log_id": log_id, "stacktrace": stack, "stacktrace_status": "available", "context": {"coverage": {"gaps": [{"missing": 36}]}, "recovery": "queued"}, "truncated": False, "redacted": False}
    assert response.headers["cache-control"] == "no-store"


def test_no_historical_stack_is_fabricated(env):
    payload = detail(env, listed(env)["entries"][0]["log_id"]).json()
    assert payload["stacktrace"] is None
    assert payload["stacktrace_status"] == "not_recorded"
    assert payload["context"]["coverage"]["gaps"][0]["available"] == 24


def test_plaintext_following_lines_are_not_attached_to_other_record(env):
    env.path.write_text("failure summary\nTraceback (most recent call last):\nprivate adjacent line\n")
    entry = next(x for x in listed(env)["entries"] if x["message"] == "failure summary")
    assert detail(env, entry["log_id"]).json()["stacktrace"] is None


def test_message_traceback_is_summary_only_until_expanded(env):
    message = "failure summary\nTraceback (most recent call last):\nRuntimeError: fixture"
    env.path.write_text(json.dumps(record(message)) + "\n")
    entry = listed(env)["entries"][0]
    assert entry["message"] == "failure summary"
    assert detail(env, entry["log_id"]).json()["stacktrace"] == message


@pytest.mark.parametrize("auth,expected", [(None, 401), (headers(roles=("reader",)), 403), (headers(expiry=-1), 401)])
def test_unauthorized_does_not_read_any_files(env, monkeypatch, auth, expected):
    log_id = listed(env)["entries"][0]["log_id"]
    def forbidden(*args, **kwargs):
        raise AssertionError("unauthorized file lookup")
    monkeypatch.setattr(system, "_prepare_log_readers", forbidden)
    for url in ("/system/logs?summary_only=true", f"/system/logs/details/{log_id}"):
        assert env.client.get(url, headers=auth or {}).status_code == expected


def test_other_admin_cannot_reuse_owner_id_and_anonymous_mode_stays_closed(env):
    log_id = listed(env)["entries"][0]["log_id"]
    assert detail(env, log_id, headers("another-admin")).status_code == 404
    env.app.state.auth_optional = True
    env.app.state.anonymous_roles = ("admin",)
    assert env.client.get(f"/system/logs/details/{log_id}").status_code == 401


@pytest.mark.parametrize("bad_id", ["unknown", "l1.a.1.a.a", "x" * 600])
def test_invalid_identifier_is_safe_404(env, bad_id):
    response = detail(env, bad_id)
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_tampered_id_is_404_without_lookup(env, monkeypatch):
    log_id = listed(env)["entries"][0]["log_id"]
    monkeypatch.setattr(system, "_prepare_log_readers", lambda *args: pytest.fail("lookup called"))
    bad_id = log_id[:-1] + ("0" if log_id[-1] != "0" else "1")
    assert detail(env, bad_id).status_code == 404


def test_append_rotation_and_duplicate_rows_have_stable_safe_identity(env):
    env.path.write_text("same message\nsame message\n")
    entries = listed(env)["entries"]
    assert len({entry["log_id"] for entry in entries}) == 2
    old_id = entries[0]["log_id"]
    with env.path.open("a") as handle:
        handle.write("new record\n")
    assert old_id in {entry["log_id"] for entry in listed(env)["entries"]}
    rotation = env.path.with_suffix(".log.2026-10-14")
    env.path.rename(rotation)
    env.path.write_text("replacement record\n")
    assert detail(env, old_id).status_code == 200
    rotation.unlink()
    response = detail(env, old_id)
    assert response.status_code == 410
    assert response.json()["detail"]["code"] == "log_detail_expired"


def test_aggregate_module_resolution_not_foo_path_or_neighbor(env):
    other = env.root / "z_service"
    other.mkdir()
    (other / "z_service.log").write_text(json.dumps(record("other", coverage={"gaps": ["other-module"]})) + "\n")
    entries = listed(env, "all")["entries"]
    target = next(x for x in entries if x["message"] == "other")
    assert detail(env, target["log_id"]).json()["context"]["coverage"]["gaps"] == ["other-module"]
    first_id = target["log_id"]
    earlier = env.root / "aaa"
    earlier.mkdir()
    (earlier / "aaa.log").write_text("new module\n")
    target2 = next(x for x in listed(env, "all")["entries"] if x["message"] == "other")
    assert first_id == target2["log_id"]


def test_symlink_outside_root_and_signed_traversal_do_not_read(env, tmp_path):
    log_id = listed(env)["entries"][0]["log_id"]
    outside = tmp_path / "not-a-log"
    outside.write_bytes(env.path.read_bytes())
    env.path.unlink()
    env.path.symlink_to(outside)
    assert detail(env, log_id).status_code == 404
    entry = LogReader(outside)._load_entries()[0]
    bad_id = details._id_for(entry, "../not-a-log", "owner", b"synthetic-log-test-secret")
    assert detail(env, bad_id).status_code == 404


@pytest.mark.parametrize("text", [
    "Authorization: Digest username=alice, response=fixture-hidden",
    "Cookie: sessionid=fixture-hidden; csrftoken=fixture-other",
    "Set-Cookie: sid=fixture-hidden; HttpOnly",
    "Proxy-Authorization: Basic fixture-hidden",
    "Bearer fixture-hidden",
    "https://user:fixture-hidden@example.test/?token=fixture-other",
    "password = 'fixture-hidden'\napi_key=fixture-other",
    "-----BEGIN PRIVATE KEY-----\nfixture-hidden\n-----END PRIVATE KEY-----",
])
def test_text_and_stack_redaction(env, text):
    env.path.write_text(json.dumps(record(exc_info=text)) + "\n")
    response = detail(env, listed(env)["entries"][0]["log_id"])
    assert response.status_code == 200
    payload = response.json()
    assert "fixture-hidden" not in json.dumps(payload)
    assert "fixture-other" not in json.dumps(payload)
    assert payload["redacted"] is True


def test_nested_sensitive_fields_redacted_but_gap_counts_retained(env):
    env.path.write_text(json.dumps(record(context={"items": [{"accessToken": "hidden", "nested": {"password": "hidden"}}], "ENV": {"VALUE": "hidden"}}, coverage={"gaps": [{"missing": 36}]})) + "\n")
    response = detail(env, listed(env)["entries"][0]["log_id"])
    assert "hidden" not in response.text
    assert response.json()["context"]["coverage"]["gaps"][0]["missing"] == 36


def test_large_and_deep_detail_is_bounded_and_reports_truncation(env):
    nested = {"large": "x" * 200000}
    for _ in range(30):
        nested = {"level": nested}
    env.path.write_text(json.dumps(record(exc_info="x" * 100000, nested=nested)) + "\n")
    response = detail(env, listed(env)["entries"][0]["log_id"])
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert len(response.content) < 70000


def test_scan_and_record_limits_are_explicit(env, monkeypatch):
    log_id = listed(env)["entries"][0]["log_id"]
    monkeypatch.setattr(details, "MAX_RECORD_BYTES", 8)
    assert detail(env, log_id).json()["detail"]["code"] == "log_detail_too_large"
    monkeypatch.setattr(details, "MAX_SCAN_BYTES", 8)
    assert detail(env, log_id).json()["detail"]["code"] == "log_detail_scan_limit"


def test_nonfinite_context_is_json_safe(env):
    env.path.write_text(json.dumps(record(stats={"nan": float("nan"), "infinity": float("inf")})) + "\n")
    response = detail(env, listed(env)["entries"][0]["log_id"])
    assert response.status_code == 200
    assert response.json()["context"]["stats"] == {"nan": "nan", "infinity": "inf"}


def test_json_exc_text_is_real_stack_but_plain_traceback_header_is_not(env):
    env.path.write_text(json.dumps(record(exc_text="stored exception text")) + "\nTraceback (most recent call last):\n")
    entries = listed(env)["entries"]
    stored = next(entry for entry in entries if entry["message"] == "cache unavailable")
    plain = next(entry for entry in entries if entry["message"].startswith("Traceback"))
    assert detail(env, stored["log_id"]).json()["stacktrace"] == "stored exception text"
    assert detail(env, plain["log_id"]).json()["stacktrace_status"] == "not_recorded"


def test_summary_file_reads_are_not_n_plus_one(env, monkeypatch):
    from ati_shared_sdk.common.log_files import LogFileTool
    env.path.write_text("\n".join(json.dumps(record(f"row-{i}")) for i in range(200)) + "\n")
    calls = []
    from ati_shared_sdk.common import retained_logs
    original_retained = retained_logs.iter_retained_lines
    def count_retained(path, root, **kwargs):
        calls.append(path)
        yield from original_retained(path, root, **kwargs)
    monkeypatch.setattr(retained_logs, "iter_retained_lines", count_retained)
    original = LogFileTool.iter_lines
    def count_reads(tool):
        calls.append(tool.path)
        yield from original(tool)
    monkeypatch.setattr(LogFileTool, "iter_lines", count_reads)
    summary = listed(env)
    assert len(summary["entries"]) == 100
    assert calls == []  # Indexed summary never invokes the full-file reader.
    calls.clear()
    env.client.get("/system/logs", headers=headers())
    assert calls == [env.path]


def test_cookie_and_jwt_in_summary_are_also_redacted(env):
    env.path.write_text(json.dumps(record("Authorization=Digest fixture-hidden", exc_info=token("hidden"))) + "\n")
    entry = listed(env)["entries"][0]
    assert "fixture-hidden" not in entry["message"]
    payload = detail(env, entry["log_id"]).json()
    assert payload["stacktrace"] == "[REDACTED]"


def test_logs_remain_accessible_without_cloud_membership(env):
    # Same actual middleware and route prefix as the production application.
    env.app.state.license_manager = SimpleNamespace(snapshot=lambda: {"runtime_lease": {"entitlements": {"local_trading.logs.enabled": False}}})
    response = env.client.get("/system/logs/details/unknown", headers=headers())
    assert response.status_code == 404  # Authenticated request reached the local log owner.


@pytest.mark.asyncio
async def test_sse_summary_no_detail_resolver_and_cursor_preserved(env, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "src.server.routes.system", system)
    env.path.with_name(env.path.name + ".2026-10-28").write_text(json.dumps(record("do not replay archive")) + "\n")
    from datetime import datetime, timedelta, timezone
    from ati_shared_sdk.common.http_security import AuthenticatedUser
    request = Request({"type": "http", "app": env.app, "headers": []})
    request.state.user = AuthenticatedUser("owner", ("admin",), datetime.now(timezone.utc), datetime.now(timezone.utc) + timedelta(hours=1))
    monkeypatch.setattr(system, "read_detail", lambda *args: pytest.fail("SSE resolved detail"))
    checks = iter([False, True])
    async def disconnected():
        return next(checks)
    request.is_disconnected = disconnected
    async def no_sleep(*args):
        return None
    monkeypatch.setattr(system.asyncio, "sleep", no_sleep)
    response = await system.log_events(request, after_sequence=None, limit=100, levels=[], start=None, end=None, search=None, module=None, summary_only=True)
    frames = [frame async for frame in response.body_iterator]
    assert len(frames) == 1
    payload = json.loads(frames[0].removeprefix("data: "))
    assert payload["entries"][0]["log_id"]
    assert payload["entries"][0]["module"] == "api"
    assert "context" not in payload["entries"][0]
    assert payload["latest_sequence"] == 0



def test_options_runtime_logger_is_discovered_with_real_source_and_permissions(env):
    """Bootstrap → structured file → real router → lazy detail, no live services."""
    import logging
    from ati_options.bootstrap import create_runtime
    from ati_shared_sdk.common.options.errors import OptionDomainError

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        # Stop before discovery/database creation, after actual logging bootstrap.
        with pytest.raises(OptionDomainError):
            create_runtime({"ATI_OPTIONS_DEPLOYMENT": "local", "LOG_DIRECTORY": str(env.root), "LOG_STREAM": "false",
                            "ATI_OPTIONS_NEW_ENTRY_ENABLED": "invalid"})
        logging.getLogger("ati_options.application").warning(
            "Options MCP request finished", extra={"event": "options.mcp.request",
                "path": "/options-api/v1/mcp", "http_status": 200,
                "request_id": "synthetic-safe-request", "token": "synthetic-not-a-real-token"})
        result = listed(env, "options_service")
        assert "options_service" in result["available_modules"]
        assert result["entries"]
        assert all(item["module"] == "options_service" for item in result["entries"])
        entry = next(item for item in result["entries"] if item["logger"] == "ati_options.application")
        payload = detail(env, entry["log_id"]).json()
        assert payload["context"]["path"] == "/options-api/v1/mcp"
        assert payload["context"]["http_status"] == 200
        assert payload["context"]["token"] == "[REDACTED]"
        assert "synthetic-not-a-real-token" not in json.dumps(result)
        assert "synthetic-not-a-real-token" not in json.dumps(payload)
        assert detail(env, entry["log_id"], headers("other-admin")).status_code == 404
        assert env.client.get("/system/logs", params={"summary_only": "true", "module": "options_service"},
                              headers=headers(roles=("viewer",))).status_code == 403
        # Exercise actual Options middleware and shared RequestIdFilter, not
        # merely a manually-created log record or caplog-only handler.
        from ati_options.application import create_app
        options = TestClient(create_app(SimpleNamespace(), jwt_secret="synthetic-secret", worker_enabled=False))
        response = options.post("/options-api/v1/mcp?state=do-not-log-state", json={
            "jsonrpc": "2.0", "id": "do-not-log-id", "method": "tools/list"})
        assert response.status_code == 401
        transport = next(item for item in listed(env, "options_service")["entries"]
                         if item["message"].startswith("options.mcp.request"))
        assert len(transport["request_id"]) == 32
        assert "request_id=" + transport["request_id"] in transport["message"]
        assert "do-not-log" not in json.dumps(transport)
        aggregate = listed(env, "all")["entries"]
        assert {item["module"] for item in aggregate} == {"api", "options_service"}
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
                handler.close()
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)


def test_native_rotation_list_to_signed_detail_and_pagination(env):
    from logging.handlers import TimedRotatingFileHandler
    import logging
    handler = TimedRotatingFileHandler(env.path, when='midnight', backupCount=7, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(message)s'))
    stack = 'Traceback (most recent call last):\nRuntimeError: archived fixture'
    env.path.write_text(json.dumps(record('archived failure', exc_info=stack, job_id='synthetic-job', password='do-not-expose')) + '\n')
    handler.doRollover()
    handler.close()
    env.path.write_text(json.dumps(record('active', timestamp='2026-10-16T05:00:00Z')) + '\n')
    first = env.client.get('/system/logs', params={'summary_only':'true', 'module':'all', 'page_size':1}, headers=headers()).json()
    assert first['pagination']['total'] == 2
    assert first['entries'][0]['message'] == 'active'
    assert first['latest_sequence'] == 0
    old = env.client.get('/system/logs', params={'summary_only':'true', 'module':'all', 'page':2, 'page_size':1}, headers=headers()).json()
    assert old['latest_sequence'] is None  # never poison the active-file tail cursor
    item = old['entries'][0]
    assert item['module'] == 'api'
    assert item['message'] == 'archived failure'
    assert 'do-not-expose' not in json.dumps(old)
    payload = detail(env, item['log_id']).json()
    assert payload['stacktrace'] == stack
    assert payload['context']['job_id'] == 'synthetic-job'
    assert payload['context']['password'] == '[REDACTED]'
    assert detail(env, item['log_id'], headers('other-admin')).status_code == 404
    assert detail(env, item['log_id'], headers(roles=('reader',))).status_code == 403
    filtered = env.client.get('/system/logs', params={'summary_only':'true', 'module':'api', 'start':'2026-10-15T04:00:00Z', 'end':'2026-10-15T06:00:00Z', 'level':'ERROR', 'search':'archived'}, headers=headers()).json()
    assert filtered['pagination']['total'] == 1
    # Legacy callers and the default SDK reader still see only the active file.
    assert env.client.get('/system/logs', headers=headers()).json()['pagination']['total'] == 1


def test_archive_module_mapping_is_not_neighbor(env):
    other = env.root / 'zzz'; other.mkdir()
    (other / 'zzz.log').write_text('new\n')
    (other / 'zzz.log.2026-10-14').write_text(json.dumps(record('old neighbor', job_id='neighbor')) + '\n')
    item = next(x for x in listed(env, 'all')['entries'] if x['message'] == 'old neighbor')
    assert item['module'] == 'zzz'
    assert detail(env, item['log_id']).json()['context']['job_id'] == 'neighbor'


def test_list_rejects_symlink_and_only_recognizes_native_rotations(env, tmp_path):
    outside = tmp_path / 'outside'; outside.write_text(json.dumps(record('outside'))+'\n')
    archive = env.path.with_name(env.path.name + '.2026-10-14')
    archive.symlink_to(outside)
    response = env.client.get('/system/logs?summary_only=true', headers=headers())
    assert response.status_code == 404
    assert 'outside' not in response.text
    archive.unlink()
    env.path.with_name(env.path.name + '.gz').write_text(json.dumps(record('not archive'))+'\n')
    assert listed(env)['pagination']['total'] == 1


def test_retained_query_budget_shared_across_modules(env, monkeypatch):
    from ati_shared_sdk.common.retained_logs import RetainedLogBudget
    other = env.root / "other"
    other.mkdir()
    (other / "other.log").write_text(json.dumps(record("other")) + "\n")
    monkeypatch.setattr(system, "RetainedLogBudget", lambda: RetainedLogBudget(files=1))
    response = env.client.get("/system/logs", params={"summary_only": "true", "module": "all"}, headers=headers())
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "log_query_scan_limit"
    assert "other" in response.json()["detail"]["available_modules"]


def test_archive_detail_fingerprint_survives_replacement_at_same_line(env):
    env.path.write_text(json.dumps(record("original", job_id="original-job")) + "\n")
    log_id = listed(env)["entries"][0]["log_id"]
    env.path.rename(env.path.with_name(env.path.name + ".2026-10-29"))
    env.path.write_text(json.dumps(record("replacement", job_id="wrong-job")) + "\n")
    assert detail(env, log_id).json()["context"]["job_id"] == "original-job"


def test_five_modules_week_has_complete_total_and_pagination(env):
    for name in ('api', 'one', 'two', 'three', 'four'):
        directory = env.root / name
        directory.mkdir(exist_ok=True)
        path = directory / (name + '.log')
        path.write_text(json.dumps(record(name)) + '\n')
        for day in range(22, 29):
            path.with_name(path.name + f'.2026-10-{day}').write_text(json.dumps(record(name)) + '\n')
    params = {'summary_only': 'true', 'module': 'all', 'page_size': 7}
    response = env.client.get('/system/logs', params=params, headers=headers())
    assert response.status_code == 200
    assert response.json()['pagination']['total'] == 40
    assert len(response.json()['entries']) == 7
    ids = set()
    for page in range(1, 7):
        result = env.client.get('/system/logs', params={**params, 'page': page}, headers=headers()).json()
        assert result['pagination']['total'] == 40
        ids.update(item['log_id'] for item in result['entries'])
    assert len(ids) == 40
    assert listed(env, 'api')['pagination']['total'] == 8
    legacy = env.client.get('/system/logs', params={'module': 'all'}, headers=headers()).json()
    assert legacy['pagination']['total'] == 5


def test_global_256_file_budget_is_explicit_and_single_module_recovers(env):
    for index in range(33):
        name = 'api' if index == 0 else f'module_{index}'
        directory = env.root / name
        directory.mkdir(exist_ok=True)
        path = directory / (name + '.log')
        path.write_text(json.dumps(record(name)) + '\n')
        for day in range(22, 29):
            path.with_name(path.name + f'.2026-10-{day}').write_text(json.dumps(record(name)) + '\n')
    params = {'summary_only': 'true', 'module': 'all', 'start': '2026-10-30T00:00:00Z'}
    response = env.client.get('/system/logs', params=params, headers=headers())
    assert response.status_code == 413
    assert response.json()['detail']['code'] == 'log_query_scan_limit'
    assert 'Select one module' in response.json()['detail']['message']
    assert 'retained file count or returned-record' in response.json()['detail']['message']
    assert 'pagination' not in response.json()
    assert listed(env, 'api')['pagination']['total'] == 8


def test_oversized_record_does_not_return_partial_total(env):
    archive = env.path.with_name(env.path.name + '.2026-10-28')
    with archive.open('wb') as handle:
        handle.truncate(32 * 1024 * 1024)
    response = env.client.get('/system/logs', params={'summary_only': 'true', 'module': 'api', 'progressive': 'false'}, headers=headers())
    assert response.status_code == 413
    assert response.json()['detail']['code'] == 'log_query_record_too_large'
    assert 'pagination' not in response.json()


def test_large_valid_archive_has_exact_indexed_pages_and_lazy_details(env, monkeypatch):
    """A normal retained archive exceeding 32 MiB is queryable, not truncated."""
    archive = env.path.with_name(env.path.name + '.2026-10-28')
    with archive.open('w') as handle:
        for index in range(700):
            handle.write(json.dumps(record(f'archive-{index}', padding='x' * 50000,
                                           exc_info='archived real stack')) + '\n')
    assert archive.stat().st_size > 32 * 1024 * 1024
    params = {'summary_only': 'true', 'module': 'all', 'page_size': 7, 'search': 'archive-', 'progressive': 'false'}
    response = env.client.get('/system/logs', params=params, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['pagination']['total'] == 700
    assert len(data['entries']) == 7
    assert 'padding' not in json.dumps(data)
    assert detail(env, data['entries'][0]['log_id']).json()['stacktrace'] == 'archived real stack'
    original = LogReader._parse_line
    calls = []
    def count_parse(reader, line, sequence):
        calls.append(sequence)
        return original(reader, line, sequence)
    monkeypatch.setattr(LogReader, '_parse_line', count_parse)
    second = env.client.get('/system/logs', params={**params, 'page': 2}, headers=headers()).json()
    assert second['pagination']['total'] == 700
    assert len(calls) == 7  # Warm page reads parse only the requested rows.
    assert not {x['log_id'] for x in data['entries']} & {x['log_id'] for x in second['entries']}


def test_index_symlink_is_rejected_without_following_target(env, tmp_path):
    target = tmp_path / 'private-cache-target'
    target.write_text('must remain unchanged')
    (env.root / '.log-query-index-v1.sqlite3').symlink_to(target)
    response = env.client.get('/system/logs', params={'summary_only': 'true'}, headers=headers())
    assert response.status_code == 404
    assert target.read_text() == 'must remain unchanged'


def test_recent_first_returns_filtered_page_while_index_is_blocked(env, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from src.server import log_preview
    from src.server.log_index import IndexedLogReader
    env.path.write_text(''.join(json.dumps(record(f'needle-{i}', request_id='wanted' if i % 2 else 'other')) + '\n'
                                for i in range(4000)))
    release, started = threading.Event(), threading.Event()
    original = IndexedLogReader._sync
    calls = []

    def blocked(reader, db, opened):
        calls.append(1)
        started.set()
        assert release.wait(10)
        return original(reader, db, opened)

    with ThreadPoolExecutor(max_workers=1) as worker:
        monkeypatch.setattr(log_preview, '_executor', worker)
        monkeypatch.setattr(log_preview, '_jobs', {})
        monkeypatch.setattr(IndexedLogReader, '_sync', blocked)
        params = {'summary_only': 'true', 'progressive': 'true', 'module': 'api', 'page_size': 7,
                  'request_id': 'wanted', 'search': 'needle', 'level': 'ERROR'}
        try:
            before = time.monotonic()
            response = env.client.get('/system/logs', params=params, headers=headers())
            elapsed = time.monotonic() - before
            assert response.status_code == 200, response.text
            first = response.json()
            assert elapsed < 1
            assert first['pagination']['total'] is None
            assert first['query_status']['complete'] is False
            assert len(first['entries']) == 7
            assert all(e['request_id'] == 'wanted' and e['level'] == 'ERROR' for e in first['entries'])
            assert started.wait(1)
            changed = env.client.get('/system/logs', params={**params, 'request_id': 'other'}, headers=headers()).json()
            assert all(e['request_id'] == 'other' for e in changed['entries'])
            assert len(calls) == 1, 'filter changes share the same background source index'
        finally:
            release.set()
        for future in list(log_preview._jobs.values()):
            future.result(timeout=10)
        # There is no push or frontend filtering: only this explicit new query
        # observes the complete index and its exact matching count.
        second = env.client.get('/system/logs', params=params, headers=headers()).json()
        assert second['query_status']['complete'] is True
        assert second['pagination']['total'] == 2000
        assert all(e['request_id'] == 'wanted' for e in second['entries'])


def test_recent_empty_subset_is_not_an_exhaustive_empty_result(env, monkeypatch):
    from src.server import log_preview
    monkeypatch.setattr(log_preview, '_start_index', lambda *_: None)
    env.path.write_text(json.dumps(record('old needle')) + '\n' +
                        ''.join(json.dumps(record('recent unrelated')) + '\n' for _ in range(2000)))
    response = env.client.get('/system/logs', params={'summary_only': 'true', 'progressive': 'true',
                                                    'search': 'old needle'}, headers=headers())
    assert response.status_code == 200
    payload = response.json()
    assert payload['entries'] == []
    assert payload['pagination']['total'] is None
    assert payload['query_status']['complete'] is False
