import json
from importlib import metadata
from pathlib import Path

import pytest

from src.ai.registry.registry_utils import capture_dependency_versions, generate_registry_manifest


def test_capture_dependency_versions(monkeypatch):
    calls = []

    def fake_version(name: str) -> str:
        calls.append(name)
        if name == "known-package":
            return "1.2.3"
        raise metadata.PackageNotFoundError  # type: ignore[attr-defined]

    from src.ai.registry import registry_utils as module

    monkeypatch.setattr(module.metadata, "version", fake_version)

    result = capture_dependency_versions(["known_package", "missing_package"])

    assert result == {"known_package": "1.2.3", "missing_package": "unknown"}
    assert calls == ["known-package", "missing-package"]


def test_generate_registry_manifest(tmp_path: Path):
    models = [
        {"model_name": "timeseries", "stage": "staging", "artifact_path": "/tmp/model.pt"},
        {"model_name": "classifier", "stage": "production", "artifact_path": "/tmp/model.pkl"},
    ]
    dependencies = {"numpy": "1.26.0", "pandas": "2.1.0"}

    manifest, paths = generate_registry_manifest("demo", models, dependencies, tmp_path)

    json_path = paths["json"]
    csv_path = paths["csv"]

    assert json_path.exists()
    assert csv_path.exists()

    with json_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    assert payload["version_id"] == "demo"
    assert payload["dependency_versions"] == dependencies
    assert payload["models"] == models

    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(fh.read().strip().splitlines())

    assert rows[0].startswith("model_name")
    assert any("timeseries" in row for row in rows[1:])
    assert any("classifier" in row for row in rows[1:])
