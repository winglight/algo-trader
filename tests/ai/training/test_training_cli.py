from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.ai.training import cli


@pytest.mark.integration
def test_cli_executes_training(tmp_path: Path) -> None:
    payload = {
        "models": ["lightgbm"],
        "data": {
            "lightgbm": {
                "features": [[0.5, 0.1], [0.6, 0.15], [0.55, 0.12], [0.52, 0.11]],
                "labels": [0.1, 0.11, 0.12, 0.09],
            }
        },
        "risk": {"metrics": {"max_drawdown": 0.03, "volatility": 0.08}},
        "rl": {"algorithm": "apex", "episodes": 2},
    }
    payload_path = tmp_path / "payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    output_path = tmp_path / "summary.json"

    argv = [
        "--payload",
        str(payload_path),
        "--output",
        str(output_path),
        "--artifacts-dir",
        str(tmp_path / "artifacts"),
        "--job-id",
        "cli-job",
    ]
    exit_code = cli.run(argv)
    assert exit_code == 0

    summary = json.loads(output_path.read_text(encoding="utf-8"))
    assert summary["job_id"] == "cli-job"
    rl_stage = summary["stages"]["rl"]
    assert Path(rl_stage["policy_path"]).exists()
    assert rl_stage["environment"]["risk_metrics"]["max_drawdown"] == 0.03
