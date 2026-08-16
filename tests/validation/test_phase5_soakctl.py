from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from scripts.validation import phase5_soakctl as soakctl


def _args(tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(
        run_id="phase5-gate-f-flat-soak-test",
        container="runner",
        base_url="http://127.0.0.1:8115",
        license_url="http://127.0.0.1:8000/api/license/environment/current",
        evidence_root=str(tmp_path),
        duration_seconds=259200,
        interval_seconds=60,
        request_timeout_seconds=30,
        max_outage_seconds=120,
        minimum_funding_boundaries=6,
        startup_timeout_seconds=1,
    )


def test_start_preflight_rejects_expired_membership(monkeypatch, tmp_path: Path) -> None:
    args = _args(tmp_path)
    monkeypatch.setattr(soakctl, "_json_url", lambda _url: {"license_state": "expired_hard"})

    with pytest.raises(soakctl.SoakControlError, match="must be active"):
        soakctl._require_start_preflight(args)


def test_start_preflight_requires_both_internal_contexts(monkeypatch, tmp_path: Path) -> None:
    args = _args(tmp_path)

    def fake_json(url: str):
        if url == args.license_url:
            return {"license_state": "active"}
        return {
            "state": "trading_ready",
            "diagnostics": {
                "contexts": {
                    "CRYPTO_SPOT": {"state": "trading_ready"},
                    "CRYPTO_PERPETUAL": {"state": "blocked"},
                }
            },
        }

    monkeypatch.setattr(soakctl, "_json_url", fake_json)
    monkeypatch.setattr(
        soakctl,
        "_container_state",
        lambda _container: {"Running": True, "Health": {"Status": "healthy"}},
    )

    with pytest.raises(soakctl.SoakControlError, match="both internal contexts"):
        soakctl._require_start_preflight(args)


def test_status_matches_exact_run_and_reads_latest_event(monkeypatch, tmp_path: Path) -> None:
    args = _args(tmp_path)
    evidence = Path(args.evidence_root) / args.run_id / "evidence.jsonl"
    evidence.parent.mkdir(parents=True)
    evidence.write_text(
        json.dumps({"event": "phase5_soak_started"})
        + "\n"
        + json.dumps({"event": "phase5_soak_sample"})
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        soakctl,
        "_container_state",
        lambda _container: {"Running": True, "Health": {"Status": "healthy"}},
    )
    monkeypatch.setattr(
        soakctl,
        "_recorder_processes",
        lambda _container: [
            {
                "pid": 42,
                "argv": [
                    "python",
                    soakctl.RECORDER_PATH,
                    "--run-id",
                    args.run_id,
                ],
            },
            {
                "pid": 84,
                "argv": [
                    "python",
                    soakctl.RECORDER_PATH,
                    "--run-id",
                    "phase5-gate-f-flat-soak-other",
                ],
            },
        ],
    )

    status = soakctl._status(args)

    assert status["recorderRunning"] is True
    assert status["recorderPids"] == [42]
    assert status["eventCount"] == 2
    assert status["lastEvent"]["event"] == "phase5_soak_sample"


def test_run_id_parser_rejects_outside_namespace() -> None:
    with pytest.raises(SystemExit):
        soakctl._parse_args(["status", "--run-id", "unsafe"])
