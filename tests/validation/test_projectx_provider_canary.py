from __future__ import annotations

import argparse
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.validation import projectx_provider_canary as canary
from scripts.validation.projectx_provider_canary import (
    CONFIRMATION_TEXT,
    ProjectXProviderCanaryError,
    execute_limit_canary,
    evaluate_preflight,
    read_scope_file,
    run,
)
from scripts.validation.projectx_read_only_soak import EvidenceWriter


NOW = datetime(2026, 7, 22, 15, 0, tzinfo=UTC)  # 10:00 CDT


def _scope_payload(**overrides):
    return {
        "account": "TOPSTEP-123",
        "contractId": "CON.F.US.MNQ.U26",
        "templateHash": "sha256:template",
        "localDeviceId": "mac-mini-local-1",
        "quantity": 1,
        "side": "BUY",
        "limitPrice": 21994.75,
        "clientOrderId": "canary-20260722-1",
        "stopLossTicks": 40,
        "takeProfitTicks": 80,
        "executeProviderMutations": True,
        "confirmRealOrderRisk": CONFIRMATION_TEXT,
        **overrides,
    }


def _status(**overrides):
    return {
        "schemaVersion": 1,
        "adapterId": "projectx_topstep",
        "executionMode": "provider_api",
        "armed": False,
        "killSwitch": True,
        "account": "TOPSTEP-123",
        "contractId": "CON.F.US.MNQ.U26",
        "templateHash": "sha256:template",
        "maxOrderQuantity": 1,
        "localDeviceId": "mac-mini-local-1",
        "quote": {
            "symbol": "MNQ",
            "bid": 21999.75,
            "ask": 22000.25,
            "last": 22000,
            "timestamp": (NOW - timedelta(seconds=1)).isoformat(),
        },
        **overrides,
    }


def _write_scope(tmp_path, **overrides):
    path = tmp_path / "scope.json"
    path.write_text(json.dumps(_scope_payload(**overrides)), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_scope_file_requires_exact_keys_confirmation_and_private_mode(tmp_path) -> None:
    path = _write_scope(tmp_path)
    scope = read_scope_file(str(path))
    assert scope.order()["quantity"] == 1
    assert scope.order()["adapter_parameters"] == {
        "stopLossTicks": 40,
        "takeProfitTicks": 80,
    }

    path.chmod(0o644)
    with pytest.raises(ProjectXProviderCanaryError, match="0400 or 0600"):
        read_scope_file(str(path))
    bad = _write_scope(tmp_path, confirmRealOrderRisk="yes")
    with pytest.raises(ProjectXProviderCanaryError, match=CONFIRMATION_TEXT):
        read_scope_file(str(bad))


def test_preflight_requires_exact_scope_fresh_away_limit_and_canary_window(tmp_path) -> None:
    scope = read_scope_file(str(_write_scope(tmp_path)))
    result = evaluate_preflight(
        status=_status(),
        open_orders=[],
        positions=[],
        run_id="provider-canary-1",
        scope=scope,
        now=NOW,
    )
    assert result.limit_distance_ticks == 20
    assert result.account_fingerprint.startswith("account_fp:")

    marketable = read_scope_file(str(_write_scope(tmp_path, limitPrice=21999.75)))
    with pytest.raises(ProjectXProviderCanaryError, match="ticks away"):
        evaluate_preflight(
            status=_status(),
            open_orders=[],
            positions=[],
            run_id="provider-canary-2",
            scope=marketable,
            now=NOW,
        )
    with pytest.raises(ProjectXProviderCanaryError, match="only from 09:30"):
        evaluate_preflight(
            status=_status(quote={**_status()["quote"], "timestamp": "2026-07-22T22:00:00Z"}),
            open_orders=[],
            positions=[],
            run_id="provider-canary-3",
            scope=scope,
            now=datetime(2026, 7, 22, 22, 0, tzinfo=UTC),
        )


def test_preflight_rejects_armed_nonflat_or_scope_mismatch(tmp_path) -> None:
    scope = read_scope_file(str(_write_scope(tmp_path)))
    with pytest.raises(ProjectXProviderCanaryError, match="start disarmed"):
        evaluate_preflight(
            status=_status(armed=True, killSwitch=False),
            open_orders=[],
            positions=[],
            run_id="provider-canary-4",
            scope=scope,
            now=NOW,
        )
    with pytest.raises(ProjectXProviderCanaryError, match="position"):
        evaluate_preflight(
            status=_status(),
            open_orders=[],
            positions=[{"position": 1}],
            run_id="provider-canary-5",
            scope=scope,
            now=NOW,
        )
    with pytest.raises(ProjectXProviderCanaryError, match="does not match"):
        evaluate_preflight(
            status=_status(account="different"),
            open_orders=[],
            positions=[],
            run_id="provider-canary-6",
            scope=scope,
            now=NOW,
        )


def test_execute_limit_canary_uses_exact_mutation_sequence_and_redacted_evidence(
    tmp_path, monkeypatch
) -> None:
    state = {"armed": False, "killSwitch": True}
    calls: list[tuple[str, str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def _respond(self, payload):
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):  # noqa: N802
            calls.append(("GET", self.path, None))
            if self.path == "/broker/provider/status":
                self._respond(_status(**state))
            elif self.path in {"/broker/orders/open", "/broker/account/positions"}:
                self._respond([])
            else:
                self.send_error(404)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            calls.append(("POST", self.path, body))
            if self.path == "/broker/provider/arm":
                state.update(armed=True, killSwitch=False)
                self._respond(_status(**state))
            elif self.path == "/broker/orders/future":
                self._respond(
                    {
                        "adapter_id": "projectx_topstep",
                        "adapter_order_id": "9001",
                        "status": "PendingSubmit",
                    }
                )
            elif self.path == "/broker/orders/9001/modify":
                self._respond({"modified": True, "order_id": "9001"})
            elif self.path == "/broker/orders/9001/cancel":
                self._respond({"status": "ok"})
            elif self.path == "/broker/provider/kill-switch":
                state.update(armed=False, killSwitch=True)
                self._respond(_status(**state))
            else:
                self.send_error(404)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(canary, "_utc_now", lambda: NOW)
    scope_path = _write_scope(tmp_path)
    try:
        args = argparse.Namespace(
            command="execute-limit-canary",
            base_url=f"http://127.0.0.1:{server.server_port}",
            run_id="provider-e2e",
            evidence_root=str(tmp_path / "evidence"),
            http_timeout_seconds=1.0,
            scope_file=str(scope_path),
        )
        assert run(args) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    mutation_paths = [path for method, path, _ in calls if method == "POST"]
    assert mutation_paths == [
        "/broker/provider/arm",
        "/broker/orders/future",
        "/broker/orders/9001/modify",
        "/broker/orders/9001/cancel",
        "/broker/provider/kill-switch",
    ]
    submitted = next(body for method, path, body in calls if path == "/broker/orders/future")
    assert submitted == {
        "symbol": "MNQ",
        "side": "BUY",
        "quantity": 1,
        "order_type": "LMT",
        "limit_price": 21994.75,
        "tif": "DAY",
        "client_order_id": "canary-20260722-1",
        "adapter_parameters": {"stopLossTicks": 40, "takeProfitTicks": 80},
    }
    evidence = (tmp_path / "evidence" / "provider-e2e" / "evidence.jsonl").read_text()
    summary = json.loads(
        (tmp_path / "evidence" / "provider-e2e" / "summary.json").read_text()
    )
    assert summary["status"] == "passed"
    assert summary["finalKillSwitch"] is True
    assert "TOPSTEP-123" not in evidence
    assert "CON.F.US.MNQ.U26" not in evidence


def test_preflight_command_never_calls_post(tmp_path, monkeypatch) -> None:
    calls: list[str] = []

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        def get(self, path):
            calls.append(f"GET {path}")
            if path == "/broker/provider/status":
                return _status()
            return []

        def post(self, path, body):
            calls.append(f"POST {path}")
            raise AssertionError("preflight must not call POST")

    monkeypatch.setattr(canary, "LoopbackProviderClient", Client)
    monkeypatch.setattr(canary, "_utc_now", lambda: NOW)
    args = argparse.Namespace(
        command="preflight",
        base_url="http://127.0.0.1:8115",
        run_id="provider-preflight",
        evidence_root=str(tmp_path),
        http_timeout_seconds=1.0,
        scope_file=None,
    )

    assert run(args) == 0
    assert calls == [
        "GET /broker/provider/status",
        "GET /broker/orders/open",
        "GET /broker/account/positions",
    ]


def test_unexpected_system_failure_still_engages_kill_switch_and_records_failure(
    tmp_path,
) -> None:
    scope = read_scope_file(str(_write_scope(tmp_path)))
    preflight = evaluate_preflight(
        status=_status(),
        open_orders=[],
        positions=[],
        run_id="provider-cleanup",
        scope=scope,
        now=NOW,
    )

    class Client:
        def __init__(self):
            self.killed = False

        def post(self, path, _body):
            if path == "/broker/provider/arm":
                return {"armed": True, "killSwitch": False}
            if path == "/broker/orders/future":
                raise RuntimeError("unexpected local failure")
            if path == "/broker/provider/kill-switch":
                self.killed = True
                return {"armed": False, "killSwitch": True}
            raise AssertionError(path)

        def get(self, path):
            if path == "/broker/provider/status":
                return _status()
            if path in {"/broker/orders/open", "/broker/account/positions"}:
                return []
            raise AssertionError(path)

    client = Client()
    result = execute_limit_canary(
        client=client,
        writer=EvidenceWriter(tmp_path / "evidence", "provider-cleanup"),
        run_id="provider-cleanup",
        scope=scope,
        preflight=preflight,
    )

    assert client.killed is True
    assert result["status"] == "failed"
    assert result["finalKillSwitch"] is True
    assert result["failures"] == ["canary system failure: RuntimeError"]
