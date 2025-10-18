"""Regression tests for the root environment generator."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from scripts import _env_shared


@pytest.fixture()
def tmp_root_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point both the generator and shared helpers at a temporary project root."""

    monkeypatch.setattr(_env_shared, "ROOT_DIR", tmp_path)
    return tmp_path


def test_generate_root_env_preserves_overrides(tmp_root_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The generator should merge template defaults without clobbering overrides."""

    module = importlib.import_module("scripts.generate_root_env")

    template_path = tmp_root_env / ".env.example"
    output_path = tmp_root_env / ".env"
    template_path.write_text(
        "EXISTING_KEY=template\nNEW_TEMPLATE_KEY=from_template\n",
        encoding="utf-8",
    )
    output_path.write_text(
        "EXISTING_KEY=override\nCUSTOM_ONLY=custom_value\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(module, "ROOT_DIR", tmp_root_env)
    monkeypatch.setattr(module, "TEMPLATE_PATH", template_path)
    monkeypatch.setattr(module, "OUTPUT_PATH", output_path)

    rendered = module.generate_root_env()

    expected_lines = {
        "EXISTING_KEY=override",
        "NEW_TEMPLATE_KEY=from_template",
        "CUSTOM_ONLY=custom_value",
    }
    result_lines = {
        line for line in output_path.read_text(encoding="utf-8").splitlines() if line
    }

    assert expected_lines.issubset(result_lines)
    assert rendered.endswith("\n")
    assert "EXISTING_KEY=template" not in rendered
