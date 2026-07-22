from __future__ import annotations

import argparse
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.validation.projectx_read_only_soak import (
    ProjectXReadOnlyAcceptanceError,
    SoakSummary,
    evaluate_snapshot,
    parse_args,
    run,
)


def _payloads(now: datetime) -> tuple[dict, dict, dict]:
    profiles = {
        "active_profile_id": "projectx_topstep",
        "profiles": [
            {
                "profile_id": "projectx_topstep",
                "active": True,
                "execution_mode": "read_only",
            }
        ],
    }
    readiness = {
        "status": "ready",
        "connection": {
            "connected": True,
            "adapter": "projectx_topstep",
            "connected_since": (now - timedelta(seconds=10)).isoformat(),
        },
    }
    report = {
        "schemaVersion": 1,
        "adapterId": "projectx_topstep",
        "executionMode": "read_only",
        "account": {
            "id": 123,
            "name": "TOPSTEP-123",
            "balance": 50_100,
            "canTrade": True,
            "isVisible": True,
        },
        "activeContract": {
            "id": "CON.F.US.MNQ.U26",
            "symbolId": "F.US.MNQ",
            "activeContract": True,
            "tickSize": 0.25,
            "tickValue": 0.5,
        },
        "openOrders": [],
        "positions": [],
        "recentTrades": [],
        "reconciliationSequence": 3,
        "lastReconciledAt": (now - timedelta(seconds=5)).isoformat(),
        "reconciliationHistory": [
            {
                "sequence": 3,
                "unexplainedDifferenceCount": 0,
                "authoritativeSource": "projectx_rest_snapshot",
            }
        ],
        "providerCallCounts": {
            "account": 1,
            "order": 1,
            "position": 1,
            "trade": 1,
        },
        "localSimulatedOrderCount": 0,
    }
    return profiles, readiness, report


def test_evaluate_snapshot_accepts_strict_read_only_projection_without_raw_identity() -> None:
    now = datetime.now(UTC)
    profiles, readiness, report = _payloads(now)

    observation = evaluate_snapshot(
        profiles=profiles,
        readiness=readiness,
        report=report,
        run_id="acceptance-1",
        now=now,
        initial_max_reconciliation_age_seconds=60,
    )

    assert observation.reconciliation_sequence == 3
    assert observation.mutation_call_count == 0
    assert observation.unexplained_difference_count == 0
    assert observation.account_fingerprint.startswith("account_fp:")
    assert "TOPSTEP" not in repr(observation)
    assert "CON.F.US.MNQ" not in repr(observation)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("localSimulatedOrderCount", 1, "local simulated orders"),
        ("providerCallCounts", {"order_mutation": 1}, "mutation API"),
        (
            "reconciliationHistory",
            [{"unexplainedDifferenceCount": 1}],
            "unexplained differences",
        ),
    ],
)
def test_evaluate_snapshot_fails_closed_on_read_only_boundary_violation(
    field: str, value: object, message: str
) -> None:
    now = datetime.now(UTC)
    profiles, readiness, report = _payloads(now)
    report[field] = value

    with pytest.raises(ProjectXReadOnlyAcceptanceError, match=message):
        evaluate_snapshot(
            profiles=profiles,
            readiness=readiness,
            report=report,
            run_id="acceptance-2",
            now=now,
        )


def test_evaluate_snapshot_rejects_stale_initial_reconciliation() -> None:
    now = datetime.now(UTC)
    profiles, readiness, report = _payloads(now)
    report["lastReconciledAt"] = (now - timedelta(minutes=10)).isoformat()

    with pytest.raises(ProjectXReadOnlyAcceptanceError, match="stale"):
        evaluate_snapshot(
            profiles=profiles,
            readiness=readiness,
            report=report,
            run_id="acceptance-3",
            now=now,
            initial_max_reconciliation_age_seconds=300,
        )


def test_soak_summary_accepts_restart_only_with_newer_reconciliation() -> None:
    now = datetime.now(UTC)
    profiles, readiness, report = _payloads(now)
    previous = evaluate_snapshot(
        profiles=profiles,
        readiness=readiness,
        report=report,
        run_id="acceptance-4",
        now=now,
    )
    report["reconciliationSequence"] = 1
    report["lastReconciledAt"] = (now + timedelta(seconds=1)).isoformat()
    current = evaluate_snapshot(
        profiles=profiles,
        readiness=readiness,
        report=report,
        run_id="acceptance-4",
        now=now + timedelta(seconds=2),
    )
    summary = SoakSummary(run_id="acceptance-4", started_at=now.isoformat())

    summary.observe(previous, None)
    summary.observe(current, previous)

    assert summary.restart_count == 1
    assert summary.polls == 2


def test_parse_args_rejects_remote_endpoint_and_invalid_duration() -> None:
    with pytest.raises(ProjectXReadOnlyAcceptanceError, match="loopback"):
        parse_args(
            [
                "--base-url",
                "https://example.com",
                "--run-id",
                "run-1",
                "--duration-seconds",
                "1",
            ]
        )
    with pytest.raises(ProjectXReadOnlyAcceptanceError, match="positive"):
        parse_args(["--run-id", "run-1", "--duration-seconds", "0"])


def test_run_records_redacted_loopback_evidence_and_summary(tmp_path) -> None:
    now = datetime.now(UTC)
    profiles, readiness, report = _payloads(now)
    responses = {
        "/broker/profiles": profiles,
        "/readyz": readiness,
        "/broker/read-only/report": report,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            payload = responses.get(self.path)
            if payload is None:
                self.send_error(404)
                return
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        args = argparse.Namespace(
            base_url=f"http://127.0.0.1:{server.server_port}",
            run_id="loopback-e2e",
            evidence_root=str(tmp_path),
            duration_seconds=0.01,
            poll_interval_seconds=0.01,
            http_timeout_seconds=1.0,
            initial_max_reconciliation_age_seconds=300.0,
            restart_grace_seconds=0.0,
            require_restart=False,
        )
        assert run(args) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    evidence = (tmp_path / "loopback-e2e" / "evidence.jsonl").read_text()
    summary = json.loads((tmp_path / "loopback-e2e" / "summary.json").read_text())
    assert summary["status"] == "passed"
    assert summary["polls"] >= 1
    assert summary["providerMutationCallCount"] == 0
    assert "TOPSTEP-123" not in evidence
    assert "CON.F.US.MNQ.U26" not in evidence
