"""Tests for helper functions shared by environment generation scripts."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import _env_shared


@pytest.fixture()
def tmp_env_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the shared helpers to a temporary directory for the test."""

    monkeypatch.setattr(_env_shared, "ROOT_DIR", tmp_path)
    return tmp_path


def test_load_shared_env_values_reads_bom_prefixed_keys(tmp_env_root: Path) -> None:
    """Ensure `.env` files saved with a UTF-8 BOM are parsed correctly."""

    env_file = tmp_env_root / ".env"
    env_file.write_text(
        "\ufeffMARIADB_URL=mariadb://custom_user:secret@db.example.com:3306/prod\n",
        encoding="utf-8",
    )

    values = _env_shared.load_shared_env_values()

    assert (
        values["MARIADB_URL"]
        == "mariadb://custom_user:secret@db.example.com:3306/prod"
    )
