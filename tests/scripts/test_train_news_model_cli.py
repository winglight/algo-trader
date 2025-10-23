"""Tests for the ``train_news_model`` CLI utility."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.train_news_model import main


@pytest.fixture()
def sample_dataset(tmp_path: Path) -> Path:
    payload = [
        {"text": "Positive outlook for markets", "label": 1},
        {"text": "Economic slowdown raises concerns", "label": 0},
        {"text": "Companies post record profits", "label": 1},
        {"text": "Supply chain disruptions persist", "label": 0},
    ]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_cli_runs_standalone(sample_dataset: Path, tmp_path: Path) -> None:
    output_dir = tmp_path / "artefacts"
    exit_code = main([
        "--input",
        str(sample_dataset),
        "--output-dir",
        str(output_dir),
        "--epochs",
        "5",
        "--standalone",
    ])
    assert exit_code == 0
    versions = list(output_dir.iterdir())
    assert versions, "expected at least one registered version"
    model_file = versions[0] / "model.json"
    assert model_file.exists()


def test_cli_submits_to_ai_model_ops(monkeypatch: pytest.MonkeyPatch, sample_dataset: Path, tmp_path: Path) -> None:
    output_dir = tmp_path / "artefacts"
    captured: dict[str, Any] = {}

    def fake_post(url: str, json: dict[str, Any], timeout: float):  # type: ignore[override]
        captured["url"] = url
        captured["payload"] = json

        class Response:
            def raise_for_status(self) -> None:
                return None

        return Response()

    monkeypatch.setattr("scripts.train_news_model.httpx.post", fake_post)

    exit_code = main([
        "--input",
        str(sample_dataset),
        "--output-dir",
        str(output_dir),
        "--submit-to-ai-model-ops",
        "--ai-model-ops-url",
        "http://service:8080/ai-model-ops",
    ])

    assert exit_code == 0
    assert captured["url"].endswith("/news-models/register")
    assert "version" in captured["payload"]
    assert "metrics" in captured["payload"]
    metadata = captured["payload"].get("metadata", {})
    assert metadata.get("embedding_dimension", 0) >= 1
    assert metadata.get("score_min") is not None
    assert metadata.get("score_max") is not None
